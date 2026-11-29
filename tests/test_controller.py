"""Runtime controller tests driven by a mock device (no hardware needed).

A MockDevice implements the small surface the controller uses, so we can test
the connect->render path, page/profile/folder navigation, brightness, key-press
dispatch and the press flash without a real Stream Dock.
"""
import threading
import time

import pytest

# The controller imports the vendored transport SDK; skip cleanly if it can't
# load here (the offscreen smoke test covers importability in CI).
controller = pytest.importorskip("fifine_deck.controller")

from fifine_deck.controller import DeckController
from fifine_deck.model import Action, DeckConfig, Folder, Page, Profile


class MockDevice:
    """Records the calls the controller makes, so tests can assert on them."""
    KEY_COUNT = 15
    KEY_PIXEL_WIDTH = 100
    KEY_PIXEL_HEIGHT = 100
    firmware_version = "MOCK"

    def __init__(self):
        self.opened = False
        self.closed = False
        self.brightness = None
        self.callback = None
        self.key_images = {}     # index -> last image/gif set
        self.refreshes = 0
        self.gif_loop = False

        class _T:
            def sleep(self_):
                self_.slept = True
        self.transport = _T()

    def open(self):
        self.opened = True
        return True

    def init(self):
        pass

    def set_key_callback(self, cb):
        self.callback = cb

    # write_result mirrors the real transport's contract, which the monitor
    # path now acts on rather than merely logging: set_key_image_stream returns
    # the C call's result on success and None when there is no handle, because
    # it returns early and writes nothing. Returning None unconditionally, as
    # this used to, made every test render look like a write to a dead device.
    write_result = 0

    def set_key_image_pil(self, index, img):
        self.key_images[index] = img
        return self.write_result

    def set_key_gif(self, index, path):
        self.key_images[index] = ("gif", path)

    def clear_key_gif(self, index):
        self.key_images.pop(index, None)

    def set_brightness(self, pct):
        self.brightness = pct

    def refresh(self):
        self.refreshes += 1

    woke = 0

    def wakeScreen(self):
        self.woke += 1

    def clearAllIcon(self):
        self.key_images.clear()

    def close(self):
        self.closed = True

    def start_gif_loop(self):
        self.gif_loop = True

    def stop_gif_loop(self):
        self.gif_loop = False


def _connected():
    """A controller wired to a freshly-connected mock device."""
    c = DeckController(DeckConfig())
    dev = MockDevice()
    assert c._setup_device(dev) is True
    return c, dev


def test_setup_device_connects_renders_and_sets_brightness():
    c, dev = _connected()
    try:
        assert c.connected and dev.opened
        assert dev.callback is not None                 # key callback wired
        assert dev.brightness == c.config.brightness     # apply_brightness ran
        assert len(dev.key_images) == dev.KEY_COUNT       # every key rendered
    finally:
        c.stop()


def test_page_navigation_wraps():
    c, dev = _connected()
    try:
        c.config.active_profile().pages.append(Page(name="P2"))
        assert c.page_index == 0
        c.next_page(); assert c.page_index == 1
        c.next_page(); assert c.page_index == 0    # wraps (2 pages)
        c.prev_page(); assert c.page_index == 1
        c.goto_page(0); assert c.page_index == 0
    finally:
        c.stop()


def test_profile_switch_and_rotate():
    c, dev = _connected()
    try:
        p2 = Profile(name="P2")
        c.config.profiles.append(p2)
        first = c.config.active_profile_id
        c.next_profile(); assert c.config.active_profile_id == p2.id
        c.prev_profile(); assert c.config.active_profile_id == first
        c.switch_profile(p2.id); assert c.config.active_profile_id == p2.id
    finally:
        c.stop()


def test_folder_navigation():
    c, dev = _connected()
    try:
        fld = Folder(name="Apps")
        c.config.active_profile().pages[0].key(1).folder = fld
        assert c.at_root()
        c.enter_folder(fld)
        assert not c.at_root() and c.container() is fld
        c.go_back()
        assert c.at_root()
    finally:
        c.stop()


def test_brightness_clamped():
    c, dev = _connected()
    try:
        c.set_brightness(50); assert c.config.brightness == 50 and dev.brightness == 50
        c.set_brightness(500); assert c.config.brightness == 100    # clamped high
        c.adjust_brightness(-40); assert c.config.brightness == 60
    finally:
        c.stop()


def test_key_press_dispatches_action():
    from StreamDock.InputTypes import ButtonKey, EventType, InputEvent
    c, dev = _connected()
    try:
        c.config.active_profile().pages.append(Page(name="P2"))
        c.config.active_profile().pages[0].key(1).action = Action("next_page", {})
        ev = InputEvent(event_type=EventType.BUTTON, key=ButtonKey(1), state=1)
        c._key_callback(dev, ev)
        # the action runs on the worker thread — poll for the effect
        for _ in range(100):
            if c.page_index == 1:
                break
            time.sleep(0.01)
        assert c.page_index == 1
    finally:
        c.stop()


def test_flash_key_renders_pressed_image():
    c, dev = _connected()
    try:
        c.config.active_profile().pages[0].key(1).label = "X"
        dev.key_images.clear(); dev.refreshes = 0
        c.flash_key(1, True)
        assert 1 in dev.key_images and dev.refreshes >= 1
    finally:
        c.stop()


def test_render_page_no_device_still_fires_callback():
    # editing offline (no device) must still notify the GUI to resync
    c = DeckController(DeckConfig())
    try:
        fired = []
        c.on_page_changed = lambda: fired.append(True)
        c.render_page()
        assert fired == [True]
    finally:
        c.stop()


def test_page_keys_navigate_the_folder_when_inside_one():
    """next/prev/goto page must count the CONTAINER's pages: inside a folder
    they used the profile's page count, making folder pages unreachable or
    wrapping wrongly from the deck's page keys (audit finding)."""
    from fifine_deck.model import Folder, Page
    c, dev = _connected()
    try:
        prof = c.config.active_profile()          # 1 page at profile root
        folder = Folder(name="F", pages=[Page(name="F1"), Page(name="F2"),
                                         Page(name="F3")])
        # Attach it to a key: enter_folder now refuses a folder that is not
        # reachable from the active profile (orphaned-container guard).
        prof.pages[0].key(1).folder = folder
        c.enter_folder(folder)
        assert c.page().name == "F1"
        c.next_page()
        assert c.page().name == "F2", "next_page used the profile's page count"
        c.next_page(); c.next_page()
        assert c.page().name == "F1"              # wraps at the FOLDER's count
        c.prev_page()
        assert c.page().name == "F3"
        assert len(prof.pages) == 1               # profile untouched
    finally:
        c.stop()


def test_goto_page_clamps_bogus_indices():
    """'Go to page #' configured with 0 produced page_index -1; with no device
    nothing re-clamped it and the GUI page combo lost its selection."""
    from fifine_deck.model import Page
    c, dev = _connected()
    try:
        c.config.active_profile().pages.append(Page(name="P2"))
        c.goto_page(-1)                           # user typed "0"
        assert c.page_index == 0
        c.goto_page(99)
        assert c.page_index == 1                  # clamped to the last page
    finally:
        c.stop()


# ---------------------------------------------------------------------------
# 0.8.0: press-and-hold key actions (issue #4)
# ---------------------------------------------------------------------------
def _btn(state, key=1):
    from StreamDock.InputTypes import ButtonKey, EventType, InputEvent
    return InputEvent(event_type=EventType.BUTTON, key=ButtonKey(key), state=state)


def _until(cond, timeout=2.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_key_without_hold_action_fires_on_press_down():
    """Regression guard: plain keys keep firing the moment they go DOWN —
    the hold feature must add zero latency to them."""
    c, dev = _connected()
    try:
        c.config.active_profile().pages[0].key(1).action = \
            Action("brightness", {"mode": "set", "value": "30"})
        c._key_callback(dev, _btn(1))          # down only, never released
        assert _until(lambda: dev.brightness == 30)
    finally:
        c.stop()


def test_short_press_with_hold_action_fires_primary_on_release(monkeypatch):
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.25)
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("brightness", {"mode": "set", "value": "30"})
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))          # down
        time.sleep(0.05)
        assert dev.brightness != 30            # deferred: nothing on down
        c._key_callback(dev, _btn(0))          # quick release
        assert _until(lambda: dev.brightness == 30)
        time.sleep(0.35)                       # well past the threshold
        assert dev.brightness == 30            # hold action never fired
    finally:
        c.stop()


def test_long_hold_fires_hold_action_and_suppresses_primary(monkeypatch):
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.1)
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("brightness", {"mode": "set", "value": "30"})
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))          # down and keep holding
        assert _until(lambda: dev.brightness == 77)
        c._key_callback(dev, _btn(0))          # release after the hold fired
        time.sleep(0.15)
        assert dev.brightness == 77            # primary stayed suppressed
    finally:
        c.stop()


class _FakeTimer:
    """Deterministic stand-in for threading.Timer: never fires on its own,
    exposes the callback so tests can invoke the race sliver by hand."""
    instances: list = []

    def __init__(self, interval, fn):
        self.interval, self.fn, self.cancelled = interval, fn, False
        self.daemon = False
        _FakeTimer.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def test_timer_sliver_after_release_cannot_double_fire(monkeypatch):
    """The race arbiter: a hold timer that slipped past cancel() must see the
    release's claim on `fired` and do nothing."""
    monkeypatch.setattr(controller.threading, "Timer", _FakeTimer)
    _FakeTimer.instances = []
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("brightness", {"mode": "set", "value": "30"})
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))          # down (fake timer armed)
        assert len(_FakeTimer.instances) == 1
        c._key_callback(dev, _btn(0))          # release -> primary dispatched
        assert _until(lambda: dev.brightness == 30)
        _FakeTimer.instances[0].fn()           # the sliver fires anyway
        time.sleep(0.1)
        assert dev.brightness == 30            # claimed: hold did NOT run
    finally:
        c.stop()


def test_duplicate_down_events_do_not_stack_holds(monkeypatch):
    monkeypatch.setattr(controller.threading, "Timer", _FakeTimer)
    _FakeTimer.instances = []
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))
        c._key_callback(dev, _btn(1))          # device hiccup: second down
        assert len(_FakeTimer.instances) == 1  # one pending hold, not two
        assert len(c._holds) == 1
    finally:
        c.stop()


def test_folder_key_with_hold_action_still_opens_on_short_press(monkeypatch):
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.25)
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("open_folder", {})
        kc.folder = Folder(pages=[Page(name="Inside")])
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))
        c._key_callback(dev, _btn(0))          # quick press
        assert _until(lambda: c.container() is kc.folder)
        assert dev.brightness != 77
    finally:
        c.stop()


def test_folder_key_with_hold_action_holds_without_entering(monkeypatch):
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.1)
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("open_folder", {})
        kc.folder = Folder(pages=[Page(name="Inside")])
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))          # hold it
        assert _until(lambda: dev.brightness == 77)
        c._key_callback(dev, _btn(0))
        time.sleep(0.15)
        assert c.container() is not kc.folder  # folder NOT entered
    finally:
        c.stop()


def test_unplug_mid_hold_cancels_and_replug_press_works(monkeypatch):
    """Audit finding: a lost release (unplug mid-hold) left a stale _holds
    entry — the armed timer fired against a gone device and the key's next
    genuine press after replug was silently swallowed."""
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.1)
    c, dev = _connected()
    try:
        kc = c.config.active_profile().pages[0].key(1)
        kc.action = Action("brightness", {"mode": "set", "value": "30"})
        kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
        c._key_callback(dev, _btn(1))          # down...
        c._on_removed(dev)                     # ...and the deck unplugs
        assert c._holds == {}                  # entry cancelled
        time.sleep(0.2)
        assert c.config.brightness != 77       # timer did not fire the hold
        assert c._setup_device(dev)            # replug
        c._key_callback(dev, _btn(1))          # a fresh short press...
        c._key_callback(dev, _btn(0))
        assert _until(lambda: dev.brightness == 30)   # ...works normally
    finally:
        c.stop()


def test_stop_cancels_inflight_holds(monkeypatch):
    monkeypatch.setattr(controller, "HOLD_THRESHOLD", 0.1)
    c, dev = _connected()
    kc = c.config.active_profile().pages[0].key(1)
    kc.hold_action = Action("brightness", {"mode": "set", "value": "77"})
    c._key_callback(dev, _btn(1))
    c.stop()
    assert c._holds == {}
    time.sleep(0.2)
    assert c.config.brightness != 77


def test_hotplug_add_cannot_double_open_during_try_open(monkeypatch):
    """0.8.1 audit: try_open (GUI reconnect) racing the hotplug listener's
    _on_added opened the same hidraw node twice — two live transports, every
    keypress dispatched twice, and the loser leaking as a zombie reader. The
    open path is serialized now: the loser must wait, see the winner's
    device, and skip."""
    import threading

    monkeypatch.setattr(controller, "FifineDeck", MockDevice)
    c = DeckController(DeckConfig())
    dev_a, dev_b = MockDevice(), MockDevice()
    inside, release = threading.Event(), threading.Event()

    real_open = MockDevice.open

    def slow_open(self):
        inside.set()
        release.wait(2)
        return real_open(self)

    monkeypatch.setattr(MockDevice, "open", slow_open)

    class _Mgr:
        def enumerate(self):
            return [dev_a]

    c.manager = _Mgr()
    c._running = True
    try:
        t_open = threading.Thread(target=c.try_open)
        t_open.start()
        assert inside.wait(2)              # A holds the open lock, mid-open
        t_add = threading.Thread(target=lambda: c._on_added(dev_b))
        t_add.start()
        time.sleep(0.15)
        assert not dev_b.opened            # B is blocked, not double-opening
        release.set()
        t_open.join(2)
        t_add.join(2)
        assert dev_a.opened and c.device is dev_a
        assert not dev_b.opened            # loser skipped: one transport only
    finally:
        release.set()
        c.stop()


def test_failed_setup_closes_the_device_it_opened():
    """0.10.0 audit: _setup_device returned False on any post-open() failure
    without closing — open() has already started the SDK's reader and heartbeat
    threads, so the fd and both threads leaked for the process lifetime. The
    object was not even collectable (the threads hold bound methods of it), and
    self.device is only assigned after init(), so try_open's own close was
    skipped too and every later replug piled on another leak."""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    class _Flaky(MockDevice):
        closed = 0

        def open(self):
            return True

        def init(self):
            raise RuntimeError("device wedged mid-init")

        def close(self, *a, **k):
            _Flaky.closed += 1

    c = DeckController(DeckConfig())
    dev = _Flaky()
    assert c._setup_device(dev) is False
    assert _Flaky.closed == 1, "the opened device was leaked, not closed"
    assert c.device is None


def test_a_device_that_failed_to_open_is_closed_without_notifying():
    """open() returning False still leaves the FifineDeck's GifController daemon
    thread running (it starts at construction, before open), so _setup_device
    must close() the handle to stop it or every failed reconnect leaks a thread.
    But close must be notify=False: pushing a disconnect packet at a device we
    never opened is exactly what we must not do (concurrency/lifecycle audit)."""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    class _Shut(MockDevice):
        closed = 0
        notified = None

        def open(self):
            return False

        def close(self, *a, notify=True, **k):
            _Shut.closed += 1
            _Shut.notified = notify

    c = DeckController(DeckConfig())
    assert c._setup_device(_Shut()) is False
    assert _Shut.closed == 1            # the GifController thread must be stopped
    assert _Shut.notified is False      # ...but no disconnect packet is sent


def test_a_handle_with_no_firmware_is_not_reported_as_connected():
    """0.10.2 audit: _setup_device returned True even when firmware_version was
    empty — the libusb "false connect" a locked-out install gets before the udev
    rule exists. The status bar then read "connected fw=" with every key dead
    and no retry anywhere. try_open already rejected this state."""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    class _Mute(MockDevice):
        firmware_version = ""          # opens, but will not identify itself
        closed = 0

        def open(self):
            return True

        def close(self, *a, **k):
            _Mute.closed += 1

    c = DeckController(DeckConfig())
    assert c._setup_device(_Mute()) is False
    assert c.device is None
    assert _Mute.closed == 1, "the unusable handle was left open"
    assert "udev" in c.last_error, "no user-facing reason recorded"


def test_setup_device_aborts_and_closes_when_stopped_mid_open():
    """A udev add/change uevent can run _setup_device concurrently with stop().
    If stop() already ran (_stopped set), the freshly opened handle is a
    post-teardown resurrection whose SDK reader+heartbeat threads would leak, so
    _setup_device must abort and close it instead of assigning self.device.
    (concurrency/lifecycle audit)"""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    class _Dev(MockDevice):
        closed = 0

        def open(self):
            return True

        def close(self, *a, **k):
            _Dev.closed += 1

    c = DeckController(DeckConfig())
    c._stopped = True                  # stop() has already torn things down
    assert c._setup_device(_Dev()) is False
    assert c.device is None            # the handle was NOT resurrected
    assert _Dev.closed == 1            # ...and its just-started threads are closed


def test_stop_is_idempotent():
    """A re-entrant termination signal must not run stop() twice: it holds the
    non-reentrant _open_lock across teardown, so a second pass would deadlock
    re-acquiring it. The guard makes the second call a no-op. (maximum-audit)"""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig
    c = DeckController(DeckConfig())
    c.stop()
    assert c._stopped
    c.stop()                           # must return immediately, not hang or raise


def test_a_failed_open_records_why_for_the_ui():
    """"○ no device" was shown both for an absent deck and for a present one we
    lack permission to open — completely different problems for the user."""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    class _Denied(MockDevice):
        def open(self):
            return False

    c = DeckController(DeckConfig())
    assert c._setup_device(_Denied()) is False
    assert c.last_error, "no reason recorded for a permission failure"
    assert "plugdev" in c.last_error or "udev" in c.last_error


def test_a_working_device_clears_the_error():
    """The reason must not stick around after a successful connect."""
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig
    c = DeckController(DeckConfig())
    c.last_error = "stale"
    assert c._setup_device(MockDevice()) is True
    assert c.last_error == ""


def test_a_swallowed_key_write_is_logged_once_not_per_key(caplog):
    """0.10.2 audit, issue 8: set_key_image_stream returns None when the
    transport has no handle — it returns early and writes NOTHING — and a
    negative int on a C error. Every caller discarded that, which is what made
    a dead handle invisible: the app kept painting into nothing while the status
    bar said "connected". It must be logged, but not once per key per render."""
    import logging
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    c = DeckController(DeckConfig())
    with caplog.at_level(logging.WARNING, logger="fifine_deck.controller"):
        for i in range(1, 16):
            c._note_write_result(None, i)          # every key swallowed

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, f"logged {len(warnings)} times for one dead handle"
    assert c._write_failures == 15


def test_recovery_is_reported_and_resets_the_counter(caplog):
    import logging
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    c = DeckController(DeckConfig())
    c._note_write_result(None, 1)
    c._note_write_result(None, 2)
    with caplog.at_level(logging.INFO, logger="fifine_deck.controller"):
        c._note_write_result(0, 3)                 # a good write
    assert c._write_failures == 0
    assert any("landing again" in r.message for r in caplog.records)


def test_a_normal_write_logs_nothing(caplog):
    """No noise on the happy path — this runs on every key of every render."""
    import logging
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    c = DeckController(DeckConfig())
    with caplog.at_level(logging.INFO, logger="fifine_deck.controller"):
        for i in range(1, 16):
            c._note_write_result(0, i)
    assert caplog.records == []
    assert c._write_failures == 0


def test_a_negative_result_counts_as_failure(caplog):
    import logging
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    c = DeckController(DeckConfig())
    with caplog.at_level(logging.WARNING, logger="fifine_deck.controller"):
        c._note_write_result(-1, 4)
    assert c._write_failures == 1
    assert any("accepted no data" in r.message for r in caplog.records)


def _fp_controller():
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig
    c = DeckController(DeckConfig())
    c._running = True
    return c


def test_an_unchanged_key_face_is_not_rewritten():
    """render_page repaints every key on every page/profile/folder switch, and
    most pictures are byte-identical to what the key already shows. Skipping
    those cuts USB traffic and CPU — and throttles a leak inside the prebuilt
    libtransport.so: writing 15 DISTINCT keys costs ~3 kB per write and grows
    without bound (1500 writes retained 4.5 MB), while rewriting one key costs
    ~0.2 kB. Measured on the device, this took a 600-iteration soak from
    +82 MB to +7 MB."""
    from PIL import Image
    c = _fp_controller()
    img = Image.new("RGB", (112, 112), (10, 20, 30))
    assert c._key_face_changed(3, img) is True       # never seen
    assert c._key_face_changed(3, img) is False      # identical -> skip
    assert c._key_face_changed(4, img) is True       # different key
    other = Image.new("RGB", (112, 112), (10, 20, 31))
    assert c._key_face_changed(3, other) is True     # content changed -> write


def test_a_reconnect_forces_every_key_to_be_rewritten():
    """A fresh handle shows a BLANK deck. Trusting stale fingerprints there
    would leave every key dark after a replug."""
    from PIL import Image
    c = _fp_controller()
    img = Image.new("RGB", (112, 112), (10, 20, 30))
    c._key_face_changed(3, img)
    assert c._key_face_changed(3, img) is False
    c._forget_key_faces()
    assert c._key_face_changed(3, img) is True


def test_clearing_an_animation_forces_the_next_static_write():
    """clear_key_gif BLANKS the key on the device. Without dropping the
    fingerprint, a key going static-A -> gif -> static-A again matches the
    stale entry, skips the write, and stays blank forever."""
    from PIL import Image
    c = _fp_controller()
    img = Image.new("RGB", (112, 112), (10, 20, 30))
    assert c._key_face_changed(2, img) is True       # showing static A
    # ... key becomes a gif, then the gif is cleared (both pop the fingerprint)
    c._key_faces.pop(2, None)
    assert c._key_face_changed(2, img) is True, "the blanked key was not repainted"


def test_an_unfingerprintable_image_is_always_sent():
    """Never let the optimisation swallow a write it cannot reason about."""
    c = _fp_controller()

    class _Weird:
        size = (112, 112)
        mode = "RGB"

        def tobytes(self):
            raise RuntimeError("no bytes for you")

    assert c._key_face_changed(1, _Weird()) is True
    assert c._key_face_changed(1, _Weird()) is True


def test_the_action_queue_refuses_a_backlog_rather_than_replaying_it():
    """One worker runs everything in order and a multi-action delay holds it,
    so presses made meanwhile were neither run nor dropped: they piled up and
    fired all at once. Five presses of "next page" during a 2 s delay left the
    deck looking dead and then advanced five pages in one go."""
    import queue as _queue
    from fifine_deck.controller import ACTION_QUEUE_MAX
    cfg = DeckConfig()
    c = DeckController(cfg)
    try:
        blocked = threading.Event()
        release = threading.Event()
        c._enqueue(lambda: (blocked.set(), release.wait(10)))
        assert blocked.wait(5), "the worker never started"

        for _ in range(ACTION_QUEUE_MAX * 3):
            c._enqueue(lambda: None)
        assert c._action_queue.qsize() <= ACTION_QUEUE_MAX
        assert c._dropped_actions > 0, "an unbounded backlog was accepted"
    finally:
        release.set()
        c.stop()


def test_stop_does_not_block_on_a_full_action_queue():
    """The shutdown sentinel is put on the same bounded queue, so a plain put()
    would wait behind a worker stuck in a multi-action delay."""
    cfg = DeckConfig()
    c = DeckController(cfg)
    blocked = threading.Event()
    release = threading.Event()
    try:
        c._enqueue(lambda: (blocked.set(), release.wait(10)))
        assert blocked.wait(5)
        for _ in range(c._action_queue.maxsize * 2):
            c._enqueue(lambda: None)
        done = threading.Event()
        threading.Thread(target=lambda: (c.stop(), done.set()), daemon=True).start()
        assert done.wait(10), "stop() blocked on the full queue"
    finally:
        release.set()


def test_a_positive_transport_error_counts_as_failure(caplog):
    """TransportResult is c_uint32: 0 == success, non-zero == error. The old
    `< 0` check never fired on an unsigned value, so a real C-level device
    error (a positive TransportResult) was silently treated as a successful
    write. The failure test must be `!= 0`."""
    import logging
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig

    c = DeckController(DeckConfig())
    with caplog.at_level(logging.WARNING, logger="fifine_deck.controller"):
        c._note_write_result(5, 4)             # a positive error code
    assert c._write_failures == 1, "a positive TransportResult was read as success"
    assert any("accepted no data" in r.message for r in caplog.records)
    # and a subsequent 0 (success) resets it
    c._note_write_result(0, 4)
    assert c._write_failures == 0


def test_sleep_and_wake_the_deck():
    """The 'sleep deck with the screen' feature: sleep_screen puts the device to
    sleep, wake_screen wakes it and repaints the current page (the panel is
    blank after sleep, so faces must be forgotten first)."""
    c, dev = _connected()
    try:
        c.sleep_screen()
        assert dev.transport.slept is True
        dev.refreshes = 0
        dev.key_images.clear()
        c.wake_screen()
        assert dev.woke == 1
        assert len(dev.key_images) == dev.KEY_COUNT   # repainted after wake
    finally:
        c.stop()


def test_wake_screen_is_safe_with_no_device():
    from fifine_deck.controller import DeckController
    from fifine_deck.model import DeckConfig
    c = DeckController(DeckConfig())
    c.wake_screen()          # must not raise with device is None
    c.stop()


# ---------------------------------------------------------------------------
# wide-audit round: navigation, unplug-hold race, flash restore
# ---------------------------------------------------------------------------
def test_enter_folder_refuses_an_orphaned_folder():
    """A folder press queued behind a slow multi-action can land after the GUI
    deleted its page; installing that orphaned container showed a location
    whose edits never reach disk. enter_folder must refuse it."""
    from fifine_deck.model import Folder, Page
    c, dev = _connected()
    try:
        orphan = Folder(name="F", pages=[Page(name="F1")])   # attached nowhere
        c.enter_folder(orphan)
        assert c._nav == [] and c.page().name == "Main", \
            "an unreachable folder was installed"
    finally:
        c.stop()


def test_hold_armed_after_unplug_drain_self_cancels():
    """Unplug race: _on_removed nulls the device then drains holds, but the
    reader can arm a NEW hold just after the drain — it must self-cancel at the
    arm site or the long-press fires against a gone device."""
    from fifine_deck.model import Action
    c, dev = _connected()
    try:
        kc = c.page().key(1)
        kc.hold_action = Action("hotkey", {"keys": "a"})     # hold-capable key
        with c._lock:
            c.device = None                                   # unplug just landed
        c._key_callback(dev, _btn(1))                         # press arrives late
        assert c._holds == {}, "hold survived the unplug and would still fire"
    finally:
        c.stop()


def test_flash_restores_even_if_glow_turned_off_mid_press():
    """Unticking glow between press and release used to skip the restore,
    freezing the brightened face behind a matching stale fingerprint."""
    c, dev = _connected()
    try:
        # Compare the IMAGE actually sent, not the dict length: key_images is
        # keyed by index, so len() never changes for the same key and the old
        # assertion was true even when the release repainted nothing at all.
        c.flash_key(1, pressed=True)                          # glow on: flashes
        assert 1 in c._flashed
        pressed_face = dev.key_images[1]
        c.config.glow = False                                 # user unticks glow
        c.flash_key(1, pressed=False)                         # release
        assert 1 not in c._flashed, "restore did not run"
        assert dev.key_images[1] is not pressed_face, \
            "the release wrote nothing: the key stays visually stuck bright"
        assert dev.key_images[1].tobytes() != pressed_face.tobytes(), \
            "the release rewrote the SAME brightened face"
    finally:
        c.stop()


def test_flash_release_without_press_is_a_noop():
    """The restore only runs for keys actually flashed: glow was off at press
    time, so the release must not write anything."""
    c, dev = _connected()
    try:
        c.config.glow = False
        c.flash_key(1, pressed=True)                          # gated: no flash
        n = dev.refreshes
        c.flash_key(1, pressed=False)
        assert dev.refreshes == n, "release wrote although nothing was flashed"
    finally:
        c.stop()


def test_warm_icon_cache_covers_every_profile_and_nested_folders(tmp_path, monkeypatch):
    from PIL import Image
    from fifine_deck import rendering
    from fifine_deck.model import KeyConfig
    paths = []
    for name in ("root", "folder", "other"):
        p = tmp_path / f"{name}.png"
        Image.new("RGBA", (800, 800), (255, 0, 0, 255)).save(p)
        paths.append(str(p))
    root, inner, other = paths
    folder = Folder(pages=[Page(keys={1: KeyConfig(icon=inner, label="in")})])
    cfg = DeckConfig(profiles=[
        Profile(pages=[Page(keys={1: KeyConfig(icon=root),
                                  2: KeyConfig(label="dir", folder=folder)})]),
        Profile(pages=[Page(keys={3: KeyConfig(icon=other, label="o")})]),
    ])
    c = DeckController(cfg)
    try:
        c.warm_icon_cache((100,)).join(timeout=10)
        opened = []
        real_open = Image.open
        monkeypatch.setattr(Image, "open",
                            lambda fp, *a, **kw: opened.append(fp) or real_open(fp, *a, **kw))
        rendering.render_key(100, "", root)
        rendering.render_key(100, "in", inner)
        rendering.render_key(100, "o", other)
        assert opened == []
    finally:
        c.stop()
