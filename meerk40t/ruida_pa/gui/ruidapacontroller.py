"""RuidaPA Controller / status window.

A near copy of the reference ruida controller window
(``meerk40t/ruida/gui/ruidacontroller.py``) with the names changed and the
event handling adapted to the ruida-pa events channel.
"""

import threading

import wx

from meerk40t.gui.icons import (
    get_default_icon_size,
    icons8_connected,
    icons8_disconnected,
)
from meerk40t.gui.mwindow import MWindow
from meerk40t.gui.wxutils import TextCtrl, dip_size, wxButton
from meerk40t.kernel import signal_listener

_ = wx.GetTranslation


class RuidaPaControllerPanel(wx.ScrolledWindow):
    def __init__(self, *args, context=None, **kwargs):
        kwargs["style"] = kwargs.get("style", 0) | wx.TAB_TRAVERSAL
        wx.ScrolledWindow.__init__(self, *args, **kwargs)
        self.context = context
        themes = getattr(self.context, "themes", None)
        if themes is not None:
            themes.set_window_colors(self)

        font = wx.Font(
            10,
            wx.FONTFAMILY_TELETYPE,
            wx.FONTSTYLE_NORMAL,
            wx.FONTWEIGHT_NORMAL,
        )
        self.button_device_connect = wxButton(self, wx.ID_ANY, _("Connection"))
        self.service = self.context.device
        self._buffer = ""
        self._buffer_lock = threading.Lock()
        self.text_usb_log = TextCtrl(
            self, wx.ID_ANY, "", style=wx.TE_MULTILINE | wx.TE_READONLY
        )
        self.text_usb_log.SetFont(font)

        self.__set_properties()
        self.__do_layout()

        self.Bind(
            wx.EVT_BUTTON, self.on_button_start_connection, self.button_device_connect
        )
        # end wxGlade
        self.max = 0
        self.state = None
        self.initial_color = "#808080"
        self.disconnected_color = "#dfdf00"
        self.idle_color = "#00ff00"
        self.moving_color = "#008000"
        self.busy_color = "#ff8000"
        self.plotting_color = "#d0ffd0"
        self.color = self.initial_color
        self.busy = False
        self.last_usb_status = ""
        self.last_event_text = ""
        self.service.update_connect_status()

    def __set_properties(self):
        self.button_device_connect.SetBackgroundColour(wx.Colour(128, 128, 128))
        self.button_device_connect.SetForegroundColour(wx.BLACK)
        self.button_device_connect.SetFont(
            wx.Font(
                12,
                wx.FONTFAMILY_DEFAULT,
                wx.FONTSTYLE_NORMAL,
                wx.FONTWEIGHT_NORMAL,
                0,
                "Segoe UI",
            )
        )
        self.button_device_connect.SetToolTip(
            _("Force connection/disconnection from the device.")
        )
        self.button_device_connect.SetBitmap(
            icons8_disconnected.GetBitmap(
                use_theme=False, resize=get_default_icon_size(self.context)
            )
        )
        # end wxGlade

    def __do_layout(self):
        sizer_1 = wx.BoxSizer(wx.VERTICAL)
        connection_controller = wx.BoxSizer(wx.VERTICAL)
        connection_controller.Add(self.button_device_connect, 0, wx.EXPAND, 0)
        sizer_1.Add(connection_controller, 0, wx.EXPAND, 0)
        static_line_2 = wx.StaticLine(self, wx.ID_ANY)
        static_line_2.SetMinSize(dip_size(self, 483, 5))
        sizer_1.Add(static_line_2, 0, wx.EXPAND, 0)
        sizer_1.Add(self.text_usb_log, 5, wx.EXPAND, 0)
        self.SetSizer(sizer_1)
        self.Layout()

    def update_text(self, text):
        # Runs on the ruida-pa event worker thread. Only mutate the
        # lock-guarded state here: wxPython widgets are not thread-safe, so
        # the button repaint is deferred to update_text_gui() on the main
        # thread (via the ruida_pa_controller_update signal).
        with self._buffer_lock:
            if isinstance(text, str):
                if text == self.last_event_text:
                    return
                self.last_event_text = text
                self._buffer += f"{text}\n"
                _txt = text.strip()
                _lower = _txt.lower()
                # Note: "disconnected" must be checked before "connected",
                # since the former textually contains the latter.
                if "disconnected" in _lower:
                    self.busy = False
                    self.color = self.disconnected_color
                elif "moving" in _lower:
                    self.busy = True
                    self.color = self.moving_color
                elif "busy" in _lower:
                    self.busy = True
                    self.color = self.busy_color
                elif "plotting" in _lower:
                    self.color = self.plotting_color
                elif "connected" in _lower or "idle" in _lower:
                    self.busy = False
                    self.color = self.idle_color
        self.context.signal("ruida_pa_controller_update")

    @signal_listener("ruida_pa_controller_update")
    def update_text_gui(self, origin):
        # Main thread (kernel signal dispatch): safe to touch wx widgets.
        with self._buffer_lock:
            buffer = self._buffer
            self._buffer = ""
        self.text_usb_log.AppendText(buffer)
        self.button_device_connect.SetBackgroundColour(self.color)

    def set_button_connected(self):
        self.button_device_connect.SetBackgroundColour(self.color)
        self.button_device_connect.SetBitmap(
            icons8_connected.GetBitmap(
                use_theme=False, resize=get_default_icon_size(self.context)
            )
        )
        self.button_device_connect.Enable()

    def set_button_disconnected(self):
        self.color = self.disconnected_color
        self.button_device_connect.SetBackgroundColour(self.color)
        self.button_device_connect.SetBitmap(
            icons8_disconnected.GetBitmap(
                use_theme=False, resize=get_default_icon_size(self.context)
            )
        )
        self.button_device_connect.Enable()

    def set_button_initial(self):
        self.color = self.initial_color
        self.button_device_connect.SetBackgroundColour(self.color)
        self.button_device_connect.SetBitmap(
            icons8_disconnected.GetBitmap(
                use_theme=False, resize=get_default_icon_size(self.context)
            )
        )
        self.button_device_connect.Enable()

    @signal_listener("pipe;usb_status")
    def on_usb_update(self, origin=None, status=None):
        if origin != self.service.path:
            return
        if status == self.last_usb_status:
            return
        self.last_usb_status = status
        if status is None:
            status = "Unknown"
        if "Connected" in status:
            _s = "Connected"
        else:
            _s = status
        if _s == "Connected" and "(" not in status:
            # Some sources emit a bare "Connected"; add the interface when
            # the adapter has learned it (USB/UDP/TCP).
            adapter = getattr(getattr(self.service, "driver", None), "adapter", None)
            transport = getattr(adapter, "transport_type", None)
            if transport:
                status = f"{status} ({str(transport).upper()})"
        if _s in ["Connecting", "Connected", "Disconnected", "Disabled"]:
            self.button_device_connect.SetLabel(_(status))
        if _s == "Disabled":
            self.set_button_initial()
        elif self.service.connected:
            self.set_button_connected()
        else:
            self.set_button_disconnected()

    def on_button_start_connection(self, event):  # wxGlade: Controller.<event_handler>
        if self.service.is_busy:
            self.update_text(
                _("Job in progress. Abort the job or wait for it to complete.")
            )
            return
        if self.service.driver_exists:
            self.service("disconnect\n")
        else:
            self.service("connect\n")

    def pane_show(self):
        self._name = self.service.safe_label
        self.context.channel(f"{self._name}/events").watch(self.update_text)

        # Seed the button label from the current adapter state immediately so
        # the window does not briefly show the default wx label "Connection".
        self.on_usb_update(
            self.service.path,
            self.service.driver.adapter.connected_status(),
        )

    def pane_hide(self):
        self.context.channel(f"{self._name}/events").unwatch(self.update_text)


class RuidaPaController(MWindow):
    def __init__(self, *args, **kwds):
        super().__init__(499, 170, *args, **kwds)
        self.panel = RuidaPaControllerPanel(self, wx.ID_ANY, context=self.context)
        self.sizer.Add(self.panel, 1, wx.EXPAND, 0)
        self.add_module_delegate(self.panel)
        self.SetTitle(_("RuidaPA Controller"))
        _icon = wx.NullIcon
        _icon.CopyFromBitmap(icons8_connected.GetBitmap())
        self.SetIcon(_icon)
        self.Layout()
        self.restore_aspect()

    def window_open(self):
        self.panel.pane_show()

    def window_close(self):
        self.panel.pane_hide()

    @staticmethod
    def submenu():
        # Hint for translation: _("Device-Control"), _("RuidaPA Controller")
        return "Device-Control", "RuidaPA Controller"

    @staticmethod
    def helptext():
        return _("Display the RuidaPA controller window")
