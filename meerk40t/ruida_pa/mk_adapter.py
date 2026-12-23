"""
MKAdapter

The central rewrite for the ``ruida-pa`` MeerK40t driver. Provides the same
high-level controller API that the legacy ``ruida/controller.py`` +
``ruida/rdjob.py`` pair exposed to the driver, but implemented on top of the
GlueScript API of the ``ruida-pa`` package.

Depending on ``service.driver_mode`` the adapter wraps either:

- ``RdDriver``   — in-process, the MeerK40t process opens the session itself.
- ``RpcRdDriver`` — over RPyC to the ``ruida-pa`` TUI server (``rpa-script
  --tui --rpc``); the session lives on the TUI process.

Unit conversion: MeerK40t native units are µm (micrometers); GlueScript uses
mm, so coordinates are divided by 1000 before authoring.
"""

import functools
import queue
import threading

# ruida-pa is optional; the plugin refuses to load when it is unavailable.
from ruida_pa.rpascript.gluescript import JobRunningError
from ruida_pa.ruidadriver.ruida_driver import RdDriver

from meerk40t.core.cutcode.cubiccut import CubicCut
from meerk40t.core.cutcode.dwellcut import DwellCut
from meerk40t.core.cutcode.gotocut import GotoCut
from meerk40t.core.cutcode.homecut import HomeCut
from meerk40t.core.cutcode.inputcut import InputCut
from meerk40t.core.cutcode.linecut import LineCut
from meerk40t.core.cutcode.outputcut import OutputCut
from meerk40t.core.cutcode.plotcut import PlotCut
from meerk40t.core.cutcode.quadcut import QuadCut
from meerk40t.core.cutcode.rastercut import RasterCut
from meerk40t.core.cutcode.waitcut import WaitCut
from meerk40t.core.geomstr import Geomstr
from meerk40t.core.plotplanner import PlotPlanner
from meerk40t.core.units import Length
from meerk40t.device.basedevice import PLOT_FINISH, PLOT_JOG, PLOT_RAPID

try:
    from ruida_pa.rpalib.rpyc_client import RpcRdDriver
except ImportError as e:  # pragma: no cover
    RpcRdDriver = None
    _rpc_import_error = e
else:
    _rpc_import_error = None


def rpc_support_available():
    """Return True when ruida-pa RPC (rpyc) support is importable."""
    return RpcRdDriver is not None


def _warn_if_job_running(fn):
    """Warn to the controller window instead of raising while a job runs.

    The upstream ruida-pa driver raises ``JobRunningError`` when a gluescript
    command is issued while the controller is running a job. Live commands
    (jog, home, focus, pierce, delay) are legitimately attempted in that
    state, so the adapter reports "Job Running" and drops the command rather
    than letting the exception escape to the spooler thread.
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except JobRunningError:
            self._status_out("Job Running")
            return None
    return wrapper


_TRANSPORT_EVENTS = {
    "TRANSPORT_UDP": "udp",
    "TRANSPORT_TCP": "tcp",
    "TRANSPORT_USB": "usb",
}


class MKAdapter:
    """
    GlueScript-based controller adapter.

    The RuidaPADriver talks to this object exactly as the legacy driver talked
    to ``RuidaController``/``RDJob``. All coordinate arguments are in MeerK40t
    native units (µm).
    """

    def __init__(self, service):
        self.service = service
        self._driver = None
        self._lock = threading.Lock()
        self._current_layer = 0
        self._listener_stop = False
        # Set during teardown so status events emitted by the driver's
        # disconnect() cannot repaint a stale connection state.
        self._tearing_down = False

        # Status/error/reply callbacks are delivered by RPyC (and, in direct
        # mode, by the driver) from more than one thread and can arrive out of
        # order. The registered listeners only enqueue onto this queue; a
        # single worker thread applies them in FIFO order.
        self._event_queue = queue.Queue()
        self._event_worker = None

        # Reflection of the controller state (updated from status listeners).
        self.connected = False
        self.transport_type = None  # "udp" | "tcp" | "usb"
        self.job_running = False
        self.card_id = None
        self.machine_status = 0
        self.native_x = 0
        self.native_y = 0
        self.bed_x = None
        self.bed_y = None

        # Bed dimensions in MeerK40t native units (µm). Seeded from the device
        # settings and replaced by the controller-reported BED_SIZE_X/Y when
        # they arrive. The scene<->native transforms read these at call time.
        self._bed_x_um = self._service_bed_width_um()
        self._bed_y_um = self._service_bed_height_um()

        # Select the scene<->native transform pair for the current home_corner.
        self._select_transforms()

    # ------------------------------------------------------------------ #
    # Coordinate transforms (scene <-> Ruida native)
    # ------------------------------------------------------------------ #

    def _service_bed_width_um(self):
        width = getattr(self.service, "bedwidth", None)
        if width is None:
            return 0.0
        try:
            return Length(width).um
        except (TypeError, ValueError):
            return 0.0

    def _service_bed_height_um(self):
        height = getattr(self.service, "bedheight", None)
        if height is None:
            return 0.0
        try:
            return Length(height).um
        except (TypeError, ValueError):
            return 0.0

    def _home_corner(self):
        setting = getattr(self.service, "setting", None)
        if setting is not None:
            try:
                return setting(str, "home_corner", "auto")
            except Exception:
                pass
        return getattr(self.service, "home_corner", "auto")

    # scene -> native (point), µm -> µm
    def _to_native_top_left(self, x, y):
        return x, y

    def _to_native_top_right(self, x, y):
        return self._bed_x_um - x, y

    def _to_native_bottom_left(self, x, y):
        return x, self._bed_y_um - y

    def _to_native_bottom_right(self, x, y):
        return self._bed_x_um - x, self._bed_y_um - y

    def _to_native_center(self, x, y):
        return x - self._bed_x_um / 2.0, y - self._bed_y_um / 2.0

    # scene -> native (vector), µm -> µm
    def _delta_top_left(self, dx, dy):
        return dx, dy

    def _delta_top_right(self, dx, dy):
        return -dx, dy

    def _delta_bottom_left(self, dx, dy):
        return dx, -dy

    def _delta_bottom_right(self, dx, dy):
        return -dx, -dy

    def _delta_center(self, dx, dy):
        return dx, dy

    # native -> scene (point), µm -> µm
    def _from_native_top_left(self, x, y):
        return x, y

    def _from_native_top_right(self, x, y):
        return self._bed_x_um - x, y

    def _from_native_bottom_left(self, x, y):
        return x, self._bed_y_um - y

    def _from_native_bottom_right(self, x, y):
        return self._bed_x_um - x, self._bed_y_um - y

    def _from_native_center(self, x, y):
        return x + self._bed_x_um / 2.0, y + self._bed_y_um / 2.0

    def _select_transforms(self):
        """Bind the active scene<->native transform pair for ``home_corner``.

        Selected once at connection time (and re-bound when ``home_corner``
        changes) so the hot path is a plain method call without branching.
        """
        transforms = {
            "top-left": (
                "_to_native_top_left",
                "_delta_top_left",
                "_from_native_top_left",
            ),
            "top-right": (
                "_to_native_top_right",
                "_delta_top_right",
                "_from_native_top_right",
            ),
            "bottom-left": (
                "_to_native_bottom_left",
                "_delta_bottom_left",
                "_from_native_bottom_left",
            ),
            "bottom-right": (
                "_to_native_bottom_right",
                "_delta_bottom_right",
                "_from_native_bottom_right",
            ),
            "center": ("_to_native_center", "_delta_center", "_from_native_center"),
            "auto": (
                "_to_native_top_left",
                "_delta_top_left",
                "_from_native_top_left",
            ),
        }
        corner = self._home_corner()
        to_name, delta_name, from_name = transforms.get(corner, transforms["auto"])
        self._to_native = getattr(self, to_name)
        self._to_native_delta = getattr(self, delta_name)
        self._from_native = getattr(self, from_name)

    # ------------------------------------------------------------------ #
    # Connection lifecycle
    # ------------------------------------------------------------------ #

    def _make_driver(self):
        if self.service.driver_mode == "rpc":
            if RpcRdDriver is None:
                raise RuntimeError(
                    f"ruida-pa RPC support is unavailable: {_rpc_import_error}"
                )
            driver = RpcRdDriver(
                host=self.service.rpc_host,
                port=self.service.rpc_port,
                token=self.service.rpc_token or None,
                timeout=self.service.rpc_timeout,
            )
            self._start_rpyc_event_loop(driver)
            return driver
        return RdDriver()

    def _start_rpyc_event_loop(self, driver):
        """Start a background thread that serves the RPyC connection.

        RPyC's ``connect_stream()`` does not auto-start an event loop thread
        (unlike ``rpyc.utils.classic.connect()`` which does). Without this,
        incoming callbacks sit in the socket buffer until something triggers a
        poll — which happens naturally during outgoing RPC calls but not
        otherwise. This causes status events to appear "buffered" until an
        outgoing call forces delivery.

        The thread calls ``conn.serve(0.5)`` in a loop: ``serve`` blocks up to
        0.5 s for a frame (so the loop stays responsive to ``_listener_stop``
        while idle) but dispatches each frame immediately and loops back
        without an extra sleep, so a burst of callbacks is drained
        back-to-back rather than one per interval.
        """
        import logging

        logger = logging.getLogger(__name__)
        conn = getattr(driver, "_conn", None)
        if conn is None:
            logger.warning("RpcRdDriver has no _conn attribute; event loop not started")
            return

        # Reset the stop flag before starting so the thread doesn't exit
        # immediately (open() calls close() first, which sets it True).
        self._listener_stop = False

        def _loop():
            while not self._listener_stop:
                try:
                    conn.serve(0.5)
                except EOFError:
                    break
                except Exception:
                    pass

        thread = threading.Thread(target=_loop, daemon=True, name="rpyc-serve")
        logger.info("Starting RPyC event loop thread on %s", conn)
        thread.start()

    def resolve_start_args(self):
        """
        Resolve the requested connection mode into ``start()`` arguments
        (network_host, usb_device, protocol) per plan §1.2.
        """
        mode = self.service.connection_mode
        host = self.service.network_host or None
        usb = self.service.usb_device or None
        protocol = self.service.network_protocol
        if mode == "network":
            return host, None, protocol
        if mode == "usb":
            return None, usb, protocol
        # Auto: the driver prefers USB, then falls back to the network host.
        return host, usb, protocol

    def _driver_start(self):
        host, usb, protocol = self.resolve_start_args()
        return self._driver.connect(
            network_host=host,
            usb_device=usb,
            magic=self.service.magic,
            protocol=protocol,
        )

    def _register_listeners(self):
        self._driver.register_status_listener(self._on_status)
        self._driver.register_error_listener(self._on_error)
        self._driver.register_reply_listener(self._on_reply)

    def _unregister_listeners(self):
        try:
            self._driver.unregister_status_listener(self._on_status)
        except Exception:
            pass
        try:
            self._driver.unregister_error_listener(self._on_error)
        except Exception:
            pass
        try:
            self._driver.unregister_reply_listener(self._on_reply)
        except Exception:
            pass

    def open(self):
        """
        (Re)create the underlying driver and open the connection.

        Listeners are attached before the session is started (and are
        detached only after the driver is stopped) so the lifecycle is
        symmetric.
        """
        self.close()
        self._tearing_down = False
        self._driver = self._make_driver()
        self._start_event_worker()
        self._register_listeners()
        result = self._driver_start()
        self._select_transforms()
        self._apply_current_status()
        return result

    def start(self):
        """Start the connection using current service settings."""
        self._tearing_down = False
        if self._driver is None:
            return self.open()
        self._start_event_worker()
        result = self._driver_start()
        self._select_transforms()
        self._apply_current_status()
        return result

    def stop(self):
        if self._driver is not None:
            self._driver.disconnect()
        self.connected = False

    def close(self):
        self._tearing_down = True
        # Stop the RPyC event loop before closing the driver so the poll
        # thread exits cleanly instead of trying to access a closed socket.
        self._listener_stop = True
        if self._driver is not None:
            try:
                self._driver.disconnect()
            except Exception:
                pass
            self._unregister_listeners()
            if hasattr(self._driver, "close"):
                self._driver.close()
            self._driver = None
        # Stop the event worker after the driver is torn down so an in-flight
        # nested read (e.g. CONNECTED's current_status) fails fast rather than
        # blocking the join on an unresponsive server.
        self._stop_event_worker()
        self.connected = False

    # ------------------------------------------------------------------ #
    # ruida-pa → MeerK40t listener translation (plan §5)
    # ------------------------------------------------------------------ #

    def _on_error(self, message):
        self._event_queue.put(("error", message))

    def _status_out(self, message):
        """Emit a human-readable status word to the controller events channel."""
        channel = self.service.channel(f"{self.service.safe_label}/events")
        channel(message)

    def _on_reply(self, replies):
        self._event_queue.put(("reply", replies))

    def _on_status(self, event):
        self._event_queue.put(("status", event))

    def _apply_status(self, event):
        if isinstance(event, dict):
            self._handle_status_dict(event)
            return
        # RdStatusEvent member (direct) or event name string (over RPC).
        name = getattr(event, "name", None)
        if name is None and isinstance(event, str):
            name = event
        self._handle_status_event(name)

    def _apply_error(self, message):
        channel = self.service.channel(f"{self.service.safe_label}/events")
        channel(message)

    def _apply_reply(self, replies):
        # Replies for addresses the driver handles itself are already decoded
        # into status; nothing to forward by default.
        pass

    def _event_worker_loop(self):
        """Apply queued events in FIFO order until the sentinel arrives."""
        while True:
            item = self._event_queue.get()
            if item is None:
                break
            kind, payload = item
            try:
                if kind == "status":
                    self._apply_status(payload)
                elif kind == "error":
                    self._apply_error(payload)
                else:
                    self._apply_reply(payload)
            except Exception:
                pass  # Isolate handler failures; never kill the worker

    def _start_event_worker(self):
        """Start (or ensure) the single-threaded event worker.

        Status/error/reply callbacks are delivered from more than one thread
        and can arrive out of order. The registered listeners only enqueue;
        this worker applies the events in arrival order on a single thread so
        controller state is never updated concurrently.
        """
        if self._event_worker is not None and self._event_worker.is_alive():
            return
        # Drop any stale events left over from a previous connection.
        try:
            while True:
                self._event_queue.get_nowait()
        except queue.Empty:
            pass
        self._event_worker = threading.Thread(
            target=self._event_worker_loop, daemon=True, name="ruida-pa-events"
        )
        self._event_worker.start()

    def _stop_event_worker(self):
        """Stop the event worker, draining it first where possible."""
        worker = self._event_worker
        self._event_worker = None
        if worker is None:
            return
        try:
            self._event_queue.put_nowait(None)
        except Exception:
            pass
        worker.join(timeout=2.0)

    def _read_current_status(self):
        """Return the driver's ``current_status`` snapshot as a local dict.

        ``current_status`` is a plain dict on the direct driver and a property
        returning a local dict (via ``obtain``) on the RPC driver; both are
        read the same way here. Returns ``None`` when the driver is absent or
        the read fails so callers can fall back gracefully.
        """
        if self._driver is None:
            return None
        try:
            status = self._driver.current_status
            if callable(status):
                status = status()
        except Exception:
            return None
        if not isinstance(status, dict):
            return None
        return status

    def _transport_from_status(self, status=None):
        """Return the transport name ("usb"/"tcp"/"udp") from a status snapshot.

        Parses the ``TRANSPORT`` field of the given snapshot. When ``status``
        is ``None`` the driver's ``current_status`` is read fresh.
        """
        if status is None:
            status = self._read_current_status()
        if not isinstance(status, dict):
            return None
        value = status.get("TRANSPORT")
        if isinstance(value, (tuple, list)):
            value = value[0] if value else None
        if value is None:
            return None
        name = str(value).upper()
        if "USB" in name:
            return "usb"
        if "TCP" in name:
            return "tcp"
        if "UDP" in name:
            return "udp"
        return None

    def _interface_label(self, status=None):
        """Return the display label ("USB"/"UDP"/"TCP") for the active link.

        Prioritizes the driver's live ``current_status`` (which reflects the
        actual connection) over ``transport_type`` which is set by TRANSPORT
        events that only indicate what type of connection is being tried or
        available — not necessarily connected.

        When no transport information is available, returns "UNKNOWN" rather
        than guessing from service settings.
        """
        transport = self._transport_from_status(status)
        if transport is None:
            # Fallback to the last known transport type (from a TRANSPORT
            # event) when the driver has not yet reported its status.
            transport = self.transport_type
        if transport is None:
            return "UNKNOWN"
        return str(transport).upper()

    def _connected_label(self, status=None):
        label = self._interface_label(status)
        return f"Connected ({label})" if label else "Connected"

    @property
    def driver_exists(self):
        """True when the underlying driver object has been constructed."""
        return self._driver is not None

    def connected_status(self):
        """Return the ``pipe;usb_status`` text for the current state.

        ``Disabled`` when the driver has not been constructed, the connected
        interface when known (e.g. ``Connected (UDP)``), and ``Disconnected``
        when the driver exists but no connection is active.
        """
        if self._driver is None:
            return "Disabled"
        return self._connected_label() if self.connected else "Disconnected"

    def _emit_connected(self, status=None):
        text = self._connected_label(status)
        self._status_out(text)
        self.service.signal("pipe;usb_status", text)

    def _apply_current_status(self):
        """Populate controller state from the driver's ``current_status`` snapshot.

        Called when a connection is established so bed dimensions, position,
        card id, and other fields are reflected immediately without waiting for
        individual status events. Returns the snapshot (or ``None``) so callers
        can reuse it without re-reading from the driver.
        """
        if self._driver is None:
            return None
        status = self._read_current_status()
        if not isinstance(status, dict):
            return None
        self._handle_status_dict(status)
        return status

    def _handle_status_event(self, name):
        if self._tearing_down:
            # Teardown in progress: the driver emits its terminal status
            # events synchronously during disconnect(); ignore them so the
            # controller does not repaint a stale connection state.
            return
        if name is None:
            return
        service = self.service
        if name in ("CONNECTED", "RECONNECTED"):
            self.connected = True
            status = self._apply_current_status()
            self._emit_connected(status)
        elif name in ("DISCONNECTED", "TERMINATED"):
            self.connected = False
            self._status_out("Disconnected")
            service.signal("pipe;usb_status", "Disconnected")
        elif name in _TRANSPORT_EVENTS:
            # Transport events indicate which type of connection is being
            # tried or available — not that it is actually connected.
            self.transport_type = _TRANSPORT_EVENTS[name]
            if self.connected:
                self._emit_connected()

    def _handle_status_dict(self, status):
        service = self.service
        driver = getattr(service, "driver", None)
        position_changed = False
        if "POSITION_X" in status:
            value = status["POSITION_X"]
            x_um = float(value[0]) * 1000.0
            self.native_x, _ = self._from_native(x_um, 0.0)
            if driver:
                driver.native_x = self.native_x
            position_changed = True
        if "POSITION_Y" in status:
            value = status["POSITION_Y"]
            y_um = float(value[0]) * 1000.0
            _, self.native_y = self._from_native(0.0, y_um)
            if driver:
                driver.native_y = self.native_y
            position_changed = True
        if position_changed:
            if driver is not None and hasattr(driver, "position_updated"):
                driver.position_updated()
        if "BED_SIZE_X" in status:
            self.bed_x = float(status["BED_SIZE_X"][0])
            self._bed_x_um = self.bed_x * 1000.0
            service.bedwidth = Length(f"{self.bed_x:.1f}mm")
            service.signal("bedwidth", service.bedwidth, service)
        if "BED_SIZE_Y" in status:
            self.bed_y = float(status["BED_SIZE_Y"][0])
            self._bed_y_um = self.bed_y * 1000.0
            service.bedheight = Length(f"{self.bed_y:.1f}mm")
            service.signal("bedheight", service.bedheight, service)
        if "MACHINE_STATUS_JOB_RUNNING" in status:
            running = bool(status["MACHINE_STATUS_JOB_RUNNING"])
            if running != self.job_running:
                self._status_out("Busy" if running else "Idle")
            self.job_running = running
        if "CARD_ID" in status:
            self.card_id = status["CARD_ID"][1]
            service.signal("pipe;usb_status", self._connected_label(status))

    # ------------------------------------------------------------------ #
    # Job authoring (RDJob → GlueScript mapping, plan §2)
    # ------------------------------------------------------------------ #

    def write_header(self, queue):
        """
        Start a new job: ``declare_job()`` (which resets the transcript)
        followed by the power-scaling config setters.
        """
        if self._driver is None:
            # Offline authoring (e.g. `.rd` export) does not require a session.
            self._driver = self._make_driver()
        driver = self._driver
        label = getattr(self.service, "label", "RuidaPA")
        driver.declare_job(label, ref_point="MACHINE")
        # declare_job() resets the transcript, so the power-scaling setter must
        # be emitted after it. Always emit it so the panel setting is honored
        # (GlueScript defaults power_scaling_enabled to True).
        driver.set_power_scaling_enabled(self.service.enable_power_scaling)
        if self.service.enable_power_scaling:
            driver.set_power_floor(self.service.power_floor)

    def write_settings(self, settings, raster=False):
        """
        Declare one GlueScript layer for the given MeerK40t settings dict.
        """
        driver = self._driver
        part = settings.get("part", 0)
        layer = int(part) + 1
        self._current_layer = layer
        label = settings.get("desc") or f"Layer {layer}"
        color = self._format_color(settings.get("color"))
        mode = "IMAGE" if raster else "VECTOR"
        speed = settings.get("speed", 100.0)
        if speed <= 0:
            speed = 100.0
        frequency = settings.get("frequency", 20.0)
        power = settings.get("power", self.service.default_power * 10.0) / 10.0
        overscan = self._overscan_for(settings, raster)
        driver.declare_layer(
            label,
            color,
            mode=mode,
            overscan=overscan,
            speed=speed,
            frequency=frequency,
            min_power_1=power,
            max_power_1=power,
        )
        coolant = settings.get("coolant", 0)
        if coolant == 1:
            driver.air_assist_on()
        elif coolant == 2:
            driver.air_assist_off()

    def power_range(self, min_power, max_power):
        """Set an immediate power range percent (0-100) for the current layer."""
        self._driver.power_range(min_power, max_power)

    def cut_speed(self, speed):
        """Set the current layer cut speed mid-job (mm/s)."""
        self._driver.cut_speed(speed)

    def mark(self, x, y):
        """Cut to absolute position (µm) — a laser-on move."""
        nx, ny = self._to_native(x, y)
        self._driver.cut_xy_to(nx / 1000.0, ny / 1000.0)

    def jump(self, x, y):
        """Move (laser off) to absolute position (µm)."""
        nx, ny = self._to_native(x, y)
        self._driver.move_xy_to(nx / 1000.0, ny / 1000.0)

    def write_tail(self):
        """
        Finish the job: end_job(), stage, and run through the driver.
        """
        driver = self._driver
        driver.end_job()
        driver.stage_gluescript()
        driver.run_job(auto_checksum=True)

    # ------------------------------------------------------------------ #
    # Live / control commands
    # ------------------------------------------------------------------ #

    @_warn_if_job_running
    def focus_z(self):
        self._driver.focus_z()

    @_warn_if_job_running
    def home(self):
        self._driver.home()

    @_warn_if_job_running
    def home_z(self):
        self._driver.home_z()

    @_warn_if_job_running
    def pierce(self, time_in_ms):
        self._driver.pierce(time_in_ms)

    @_warn_if_job_running
    def add_delay(self, time_in_ms):
        self._driver.add_delay(time_in_ms)

    @_warn_if_job_running
    def laser_on_delay(self, time_in_ms):
        self._driver.laser_on_delay(time_in_ms)

    @_warn_if_job_running
    def laser_off_delay(self, time_in_ms):
        self._driver.laser_off_delay(time_in_ms)

    def pause(self):
        self._driver.pause()

    def resume(self):
        self._driver.resume()

    def stop_job(self):
        self._driver.stop_job()

    @_warn_if_job_running
    def jog_xy_to(self, x, y):
        nx, ny = self._to_native(x, y)
        self._driver.jog_xy_to(nx / 1000.0, ny / 1000.0)

    @_warn_if_job_running
    def jog_xy_rel(self, dx, dy):
        ndx, ndy = self._to_native_delta(dx, dy)
        self._driver.jog_xy_rel(ndx / 1000.0, ndy / 1000.0)

    # ------------------------------------------------------------------ #
    # Offline .rd export (no session required)
    # ------------------------------------------------------------------ #

    def stage_script(self, queue):
        """
        Build a staged GlueScript job for the given queue and return the
        assembled rpascript lines. The driver does not need to be connected.
        """
        self.write_header(queue)
        last_settings = None
        for q in queue:
            if hasattr(q, "settings"):
                current_settings = q.settings
                _raster = isinstance(q, RasterCut)
                if current_settings is not last_settings:
                    self.write_settings(current_settings, _raster)
                    last_settings = current_settings
            start_x, start_y = q.start
            self.jump(start_x, start_y)
            self._stage_cut_geometry(q)
        self._driver.end_job()
        self._driver.stage_gluescript()
        return list(self._driver.rpascript)

    def _stage_cut_geometry(self, q):
        """Author the saved-job geometry for a single cut object.

        Mirrors the per-type handling in ``RuidaPADriver.plot_start`` but for
        offline authoring: no live power/speed/position tracking. Live-only
        commands (home) are skipped since they never persist to a saved job.
        """
        if isinstance(q, LineCut):
            self.mark(*q.end)
        elif isinstance(q, QuadCut):
            interp = self.service.interpolate
            g = Geomstr()
            g.quad(complex(*q.start), complex(*q.c()), complex(*q.end))
            for p in list(g.as_equal_interpolated_points(distance=interp))[1:]:
                self.mark(p.real, p.imag)
        elif isinstance(q, CubicCut):
            interp = self.service.interpolate
            g = Geomstr()
            g.cubic(
                complex(*q.start),
                complex(*q.c1()),
                complex(*q.c2()),
                complex(*q.end),
            )
            for p in list(g.as_equal_interpolated_points(distance=interp))[1:]:
                self.mark(p.real, p.imag)
        elif isinstance(q, WaitCut):
            self.add_delay(q.dwell_time)
        elif isinstance(q, DwellCut):
            self.pierce(q.dwell_time)
        elif isinstance(q, HomeCut):
            pass  # home is live-only; never part of a saved job
        elif isinstance(q, GotoCut):
            self.mark(q.start[0], q.start[1])
        elif isinstance(q, (InputCut, OutputCut)):
            pass
        elif isinstance(q, PlotCut):
            for ox, oy, on, x, y in q.plot:
                if on > 0:
                    self.mark(x, y)
                else:
                    self.jump(x, y)
        elif isinstance(q, RasterCut):
            self._stage_raster(q)
        else:
            self.mark(*q.end)

    def _stage_raster(self, q):
        """Author a raster cut through a PlotPlanner (run-chunked moves/cuts)."""
        planner = PlotPlanner(
            dict(), single=True, ppi=False, shift=False, group=True
        )
        planner.push(q)
        for x, y, on in planner.gen():
            if on > 1:
                if isinstance(on, float):
                    on = int(on)
                if on & PLOT_FINISH:
                    break
                elif on & (PLOT_RAPID | PLOT_JOG):
                    self.jump(x, y)
                continue
            if on > 0:
                self.mark(x, y)
            else:
                self.jump(x, y)

    @staticmethod
    def _format_color(color):
        if color is None:
            return "#000000"
        if isinstance(color, str):
            if color.startswith("#"):
                return color if len(color) == 7 else "#000000"
            try:
                value = int(color)
            except ValueError:
                return "#000000"
        else:
            try:
                value = int(color)
            except (TypeError, ValueError):
                return "#000000"
        return f"#{value & 0xFFFFFF:06x}"

    @staticmethod
    def _overscan_for(settings, raster=False):
        """Select the GlueScript overscan mode for a layer.

        Args:
            settings: MeerK40t settings dict. Uses ``raster_step_x``,
                ``raster_step_y`` and ``bidirectional``.
            raster: True for raster/image layers.

        Returns:
            One of ``"NONE"``, ``"X"``, ``"X_BI"``, ``"Y"``, ``"Y_BI"``.
        """
        if not raster:
            return "NONE"
        step_x = settings.get("raster_step_x", 0)
        step_y = settings.get("raster_step_y", 0)
        if step_x and step_y:
            return "NONE"
        bidirectional = bool(settings.get("bidirectional", True))
        suffix = "_BI" if bidirectional else ""
        if step_y:
            return f"X{suffix}"
        if step_x:
            return f"Y{suffix}"
        return "NONE"


__all__ = ["MKAdapter"]
