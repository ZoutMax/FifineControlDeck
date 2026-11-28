"""MainWindow: thread marshalling, editing, and the snap device-access hint.

Runs against real Qt widgets on the offscreen platform (same as the CI smoke
test). The GUI had no unit coverage at all, yet it owns two things that have
already broken in the field: the boundary where device events cross from the
SDK's reader thread onto the Qt thread, and the snap access hint.
"""
import os
import threading

import pytest

pytest.importorskip("PyQt6")
controller_mod = pytest.importorskip("fifine_deck.controller")

from PyQt6.QtWidgets import QApplication, QMessageBox     # noqa: E402

from fifine_deck import actions                            # noqa: E402
from fifine_deck.controller import DeckController          # noqa: E402
from fifine_deck.gui import main_window as mw              # noqa: E402
from fifine_deck.gui import widgets as wdg                 # noqa: E402
from fifine_deck.model import DeckConfig                   # noqa: E402
from tests.test_controller import MockDevice               # noqa: E402


class _AutoBox(QMessageBox):
    """A QMessageBox that never blocks: exec() returns immediately, and it can
    report a button (matched by text) as clicked and tick its checkbox."""

    instances: list = []
    infos: list = []
    warns: list = []
    questions: list = []
    click_text = None
    tick = False
    answer = QMessageBox.StandardButton.No     # reply to question()

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        _AutoBox.instances.append(self)

    def exec(self):
        cb = self.checkBox()
        if _AutoBox.tick and cb is not None:
            cb.setChecked(True)
        return 0

    def clickedButton(self):
        if _AutoBox.click_text:
            for b in self.buttons():
                if _AutoBox.click_text in b.text():
                    return b
        return None

    # The static helpers build and exec their own modal, which would block the
    # test run forever — every one the GUI uses must be stubbed here.
    @staticmethod
    def information(parent, title, text, *a, **k):
        _AutoBox.infos.append(text)
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def warning(parent, title, text, *a, **k):
        _AutoBox.warns.append(text)
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def critical(parent, title, text, *a, **k):
        _AutoBox.warns.append(text)
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def question(parent, title, text, *a, **k):
        _AutoBox.questions.append(text)
        return _AutoBox.answer


@pytest.fixture
def win(qapp, monkeypatch):
    """A real MainWindow with a real controller (no device opened)."""
    _AutoBox.instances = []
    _AutoBox.infos = []
    _AutoBox.warns = []
    _AutoBox.questions = []
    _AutoBox.click_text = None
    _AutoBox.tick = False
    _AutoBox.answer = QMessageBox.StandardButton.No
    monkeypatch.setattr(mw, "QMessageBox", _AutoBox)
    # widgets.py asks too (ActionEditor._clear_key confirms before it
    # destroys a folder), and an unstubbed static question() blocks the
    # whole run on a modal that nothing will ever answer.
    monkeypatch.setattr(wdg, "QMessageBox", _AutoBox)

    cfg = DeckConfig()
    c = DeckController(cfg)
    w = mw.MainWindow(cfg, c)
    yield w, cfg, c
    w.close()
    c.stop()
    QApplication.processEvents()


# -- construction ------------------------------------------------------------

def test_window_builds_a_button_for_every_key(win):
    w, cfg, c = win
    from fifine_deck.device import DEVICE_PROFILE
    assert set(w.buttons) == set(range(1, DEVICE_PROFILE["key_count"] + 1))


# -- the thread boundary -----------------------------------------------------

def test_device_key_events_are_queued_onto_the_qt_thread(win):
    """The SDK delivers key events on its own reader thread. Touching a widget
    from there is undefined behaviour, so the controller callback only emits a
    signal, which Qt queues onto the GUI thread.

    Asserting it has NOT run before processEvents() is the whole point: if the
    bridge were ever replaced with a direct call, the flash would happen inline
    on the reader thread and this test would fail.
    """
    w, cfg, c = win
    flashes = []
    w.buttons[1].flash = lambda pressed: flashes.append(pressed)

    t = threading.Thread(target=lambda: c.on_key_event(1, True))
    t.start()
    t.join()

    assert flashes == []                 # queued, not executed on the emitter
    QApplication.processEvents()
    assert flashes == [True]             # delivered on the Qt thread


def test_connect_and_disconnect_callbacks_survive_a_background_thread(win):
    """on_connect/on_disconnect fire from the hotplug listener thread."""
    w, cfg, c = win
    c.device = MockDevice()
    for cb in (c.on_connect, c.on_disconnect):
        t = threading.Thread(target=lambda cb=cb: cb(c.device) if cb is c.on_connect else cb())
        t.start()
        t.join()
    QApplication.processEvents()         # must not raise


def test_unknown_key_index_is_ignored(win):
    """A stray index from the device must not raise on the GUI thread."""
    w, cfg, c = win
    c.on_key_event(999, True)
    QApplication.processEvents()


# -- editing -----------------------------------------------------------------

def test_dropping_an_action_binds_it_with_a_default_icon(win):
    w, cfg, c = win
    w._on_action_dropped(3, "volume")
    kc = cfg.active_profile().pages[0].key(3)
    assert kc.action.type == "volume"
    # BOTH halves of the identity, separately: the old `icon or label`
    # disjunction was blind to an icon-only regression (audit finding).
    assert kc.icon == mw.assets.library_ref("volume_up")
    assert kc.label == "Volume"


def test_selecting_a_key_tracks_the_selection(win):
    w, cfg, c = win
    w._on_key_selected(4)
    assert w.selected_index == 4


def test_external_page_change_clears_a_stale_selection(win):
    """A key action can switch page on the device. The GUI must drop its
    selection AND detach the editor, or a later edit would land on the
    wrong page's key (the docstring's hazard, now asserted directly)."""
    w, cfg, c = win
    w._on_key_selected(2)
    old_kc = c.page().key(2)
    w.editor.label_edit.setText("before switch")
    assert old_kc.label == "before switch"
    cfg.active_profile().pages.append(mw.Page(name="P2"))
    c.page_index = 1                      # the page REALLY changes
    c.on_page_changed()
    QApplication.processEvents()
    assert w.selected_index is None
    # the load-bearing half: an edit after the switch must go nowhere
    w.editor.label_edit.setText("after switch")
    assert old_kc.label == "before switch"


def test_same_page_rerender_keeps_the_selection(win):
    """A device reconnect re-renders the SAME page; wiping the selection and
    editor mid-edit (or mid-dialog) discarded the user's in-flight work
    (audit finding). Only a real page change may clear."""
    w, cfg, c = win
    w._on_key_selected(2)
    c.on_page_changed()                   # same page object, same index
    QApplication.processEvents()
    assert w.selected_index == 2
    assert w.editor._kc is c.page().key(2)


# -- profile / config switches must reset folder navigation ------------------
#
# container() returns controller._container whenever it is non-None, so a stale
# folder silently redirects EVERY later read: the page list, the previews, the
# breadcrumb, what render_page() pushes to the deck, and where edits land. If
# that folder belongs to a profile that is gone, edits go to an object no longer
# reachable from config and are dropped on the next save — while the GUI reports
# success. _del_profile and _on_profile_selected always called reset_nav();
# these two paths didn't.

def _enter_a_folder(cfg, c):
    """Navigate the controller into a folder of the active profile."""
    from fifine_deck.model import Folder
    folder = Folder(name="Media")
    cfg.active_profile().pages[0].key(1).folder = folder
    c.enter_folder(folder)
    assert c.container() is folder
    return folder


def test_adding_a_profile_leaves_the_folder_of_the_old_one(win, monkeypatch):
    w, cfg, c = win
    old_folder = _enter_a_folder(cfg, c)
    monkeypatch.setattr(mw.QInputDialog, "getText", lambda *a, **k: ("Streaming", True))

    w._add_profile()

    assert c.container() is not old_folder      # not the discarded profile's
    assert c.container() is cfg.active_profile()
    assert c.at_root()
    assert cfg.active_profile().name == "Streaming"


def test_adding_a_profile_renders_the_new_one_to_the_deck(win, monkeypatch):
    """Otherwise the deck keeps showing the previous profile's keys, so it lies
    about what pressing them will do."""
    w, cfg, c = win
    c.device = MockDevice()
    monkeypatch.setattr(mw.QInputDialog, "getText", lambda *a, **k: ("Streaming", True))
    rendered = []
    monkeypatch.setattr(c, "render_page", lambda: rendered.append(True))

    w._add_profile()
    assert rendered, "the deck was never re-rendered for the new profile"


def test_importing_a_config_drops_navigation_into_the_discarded_one(win, monkeypatch, tmp_path):
    w, cfg, c = win
    orphan = _enter_a_folder(cfg, c)

    # A valid config file to import.
    from fifine_deck.model import DeckConfig
    other = DeckConfig()
    other.active_profile().name = "Imported"
    path = tmp_path / "other.json"
    other.save(str(path))

    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        lambda *a, **k: (str(path), "JSON (*.json)"))
    _AutoBox.answer = QMessageBox.StandardButton.Yes      # confirm the replace

    w._import_config()

    assert c.container() is not orphan
    assert c.container() is cfg.active_profile()
    assert c.at_root()
    assert cfg.active_profile().name == "Imported"


# -- folders survive an action-type change -----------------------------------

def test_changing_a_folder_keys_action_keeps_the_folder(win):
    """It used to drop kc.folder — every nested page and key — the moment the
    type changed, with no confirmation and an autosave 600ms later. There is no
    undo, and re-selecting open_folder mints a NEW empty folder rather than
    restoring the old one."""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    folder = kc.folder
    assert folder is not None
    folder.pages.append(mw.Page(name="Macros"))          # user builds it out

    kc.action = mw.Action("volume", {"cmd": "mute"})     # a stray scroll does this
    w._ensure_folder(kc)

    assert kc.folder is folder, "the folder and its pages were destroyed"
    assert [p.name for p in kc.folder.pages] == ["Main", "Macros"]


def test_restoring_the_folder_action_restores_the_same_folder(win):
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    folder = kc.folder

    kc.action = mw.Action("none", {})
    w._ensure_folder(kc)
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)

    assert kc.folder is folder, "a new empty folder was minted"


def test_a_dormant_folder_survives_a_save_and_reload(win, tmp_path):
    """Keeping the folder in memory is only half of it — KeyConfig must still
    serialize it while the action isn't open_folder."""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    kc.folder.pages.append(mw.Page(name="Macros"))
    kc.action = mw.Action("none", {})                    # dormant
    w._ensure_folder(kc)

    path = tmp_path / "c.json"
    cfg.save(str(path))
    from fifine_deck.model import DeckConfig
    reloaded = DeckConfig.load(str(path)).active_profile().pages[0].key(1)
    assert reloaded.folder is not None
    assert [p.name for p in reloaded.folder.pages] == ["Main", "Macros"]


def test_the_explicit_clear_button_does_delete_the_folder(win):
    """Dormancy is for implicit action-type changes only. Pressing Clear key
    is stated intent to wipe the key: keeping the folder would render a blank
    key that silently resurrects old pages when a folder action is later
    dropped onto it."""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    assert kc.folder is not None
    # put real work inside it: a folder holding nothing but its auto-created
    # Back key is not worth a confirmation, and does not get one
    inner = kc.folder.pages[0].key(2)
    inner.label = "Inner"
    inner.action = mw.Action("launch_app", {"command": "gimp"})

    kc.label = "L"; kc.icon = "lib:star"
    kc.bg_color = "#111111"; kc.text_color = "#eeeeee"
    w.editor.set_key(kc, 1)

    # ...but it must ASK first: what the folder holds is invisible from this
    # panel, so "Clear key" reads as blanking a face, not deleting pages.
    _AutoBox.answer = QMessageBox.StandardButton.No
    w.editor.clear_btn.click()
    assert kc.folder is not None, "declining the confirmation still wiped it"
    assert kc.label == "L", "declining still cleared the rest of the key"
    assert _AutoBox.questions, "Clear key destroyed a folder without asking"

    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w.editor.clear_btn.click()            # the REAL button, not the method

    default = mw.KeyConfig()
    assert kc.folder is None
    assert kc.action.type == "none"
    assert kc.label == default.label
    assert kc.icon == default.icon
    assert kc.bg_color == default.bg_color
    assert kc.text_color == default.text_color


def test_hover_scrolling_the_step_delay_spinbox_cannot_change_it(qapp):
    """The multi-step editor pins its scroll area to a fixed height, so
    hover-scrolling past the per-step delay spinbox is routine — and an
    unfocused spinbox eats the wheel and rewrites the timing."""
    from PyQt6.QtCore import QPoint, QPointF, Qt as QtCore_Qt
    from PyQt6.QtGui import QWheelEvent
    from fifine_deck.gui.widgets import ActionParamsWidget

    w = ActionParamsWidget()
    w.set_action(mw.Action("multi", {"steps": [
        {"action": {"type": "text", "params": {"text": "x"}}, "delay": 1.0},
    ]}))
    row = w._multi_editor._rows[0]
    assert row.delay.value() == 1.0
    assert not row.delay.hasFocus()

    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, 120),
                     QtCore_Qt.MouseButton.NoButton, QtCore_Qt.KeyboardModifier.NoModifier,
                     QtCore_Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(row.delay, ev)

    assert row.delay.value() == 1.0, "hover-scroll changed the step delay"


def test_hover_scrolling_a_combo_cannot_change_it(qapp):
    """Qt lets an unfocused QComboBox eat wheel events and change value, so
    scrolling the editor panel silently rewrote whatever combo was under the
    cursor — which on the action combo destroyed the key's folder."""
    from PyQt6.QtCore import QPoint, QPointF, Qt as QtCore_Qt
    from PyQt6.QtGui import QWheelEvent
    from fifine_deck.gui.widgets import ActionParamsWidget

    w = ActionParamsWidget()
    w.set_action(mw.Action("open_folder", {}))
    combo = w.type_combo
    before = combo.currentIndex()
    assert not combo.hasFocus()

    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120),
                     QtCore_Qt.MouseButton.NoButton, QtCore_Qt.KeyboardModifier.NoModifier,
                     QtCore_Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(combo, ev)

    assert combo.currentIndex() == before, "hover-scroll changed the action type"


# -- snap device-access hint -------------------------------------------------

def _snap(monkeypatch, hint="udev rule guidance", can_install=False):
    monkeypatch.setattr(actions, "snap_usb_hint", lambda: hint)
    monkeypatch.setattr(actions, "can_install_udev_rule", lambda: can_install)


def test_no_hint_outside_a_snap(win, monkeypatch):
    _snap(monkeypatch, hint=None)
    w, cfg, c = win
    w.maybe_show_snap_hint()
    assert _AutoBox.instances == []


def test_no_hint_when_the_deck_actually_works(win, monkeypatch):
    _snap(monkeypatch)
    w, cfg, c = win
    c.device = MockDevice()              # firmware_version == "MOCK"
    w.maybe_show_snap_hint()
    assert _AutoBox.instances == []


def test_hint_shown_for_a_false_connected_device(win, monkeypatch):
    """The bug this guards: a snap locked out of hidraw still enumerates the
    deck over libusb, so `connected` is True while firmware is empty. Keying
    the check off `connected` alone hid the hint from the very user who needed
    it."""
    _snap(monkeypatch)
    w, cfg, c = win
    dev = MockDevice()
    dev.firmware_version = ""
    c.device = dev
    assert c.connected is True           # …yet not usable
    w.maybe_show_snap_hint()
    assert len(_AutoBox.instances) == 1


def test_hint_shown_when_no_device_at_all(win, monkeypatch):
    _snap(monkeypatch)
    w, cfg, c = win
    w.maybe_show_snap_hint()
    assert len(_AutoBox.instances) == 1


def test_dismissed_hint_is_never_shown_again(win, monkeypatch):
    _snap(monkeypatch)
    w, cfg, c = win
    cfg.snap_hint_dismissed = True
    w.maybe_show_snap_hint()
    assert _AutoBox.instances == []


def test_ticking_dont_show_again_persists(win, monkeypatch):
    _snap(monkeypatch)
    w, cfg, c = win
    _AutoBox.tick = True
    w.maybe_show_snap_hint()
    assert cfg.snap_hint_dismissed is True


def test_no_enable_button_when_the_installer_is_unavailable(win, monkeypatch):
    """Strict snap / non-snap: offering a button that cannot work is worse
    than plain guidance."""
    _snap(monkeypatch, can_install=False)
    w, cfg, c = win
    w.maybe_show_snap_hint()
    box = _AutoBox.instances[0]
    assert not any("Enable device access" in b.text() for b in box.buttons())


def test_enable_button_offered_in_the_classic_snap(win, monkeypatch):
    _snap(monkeypatch, can_install=True)
    w, cfg, c = win
    w.maybe_show_snap_hint()
    box = _AutoBox.instances[0]
    assert any("Enable device access" in b.text() for b in box.buttons())


def test_enable_button_installs_the_rule_then_reconnects(win, monkeypatch):
    """The one-click flow: pkexec the helper, then re-open the device so the
    keys work immediately without a relaunch."""
    calls = []
    _snap(monkeypatch, can_install=True)
    monkeypatch.setattr(actions, "install_udev_rule_pkexec",
                        lambda: (calls.append("pkexec"), (True, "installed"))[1])
    w, cfg, c = win
    monkeypatch.setattr(c, "try_open", lambda: (calls.append("try_open"), True)[1])
    _AutoBox.click_text = "Enable device access"

    w.maybe_show_snap_hint()

    assert calls == ["pkexec", "try_open"]
    assert any("ready" in t for t in _AutoBox.infos)


def test_cancelled_auth_does_not_claim_success(win, monkeypatch):
    calls = []
    _snap(monkeypatch, can_install=True)
    monkeypatch.setattr(actions, "install_udev_rule_pkexec",
                        lambda: (False, "Authentication was cancelled."))
    w, cfg, c = win
    monkeypatch.setattr(c, "try_open", lambda: calls.append("try_open") or True)
    _AutoBox.click_text = "Enable device access"

    w.maybe_show_snap_hint()

    assert calls == []                                  # no pointless reconnect
    assert not any("ready" in t for t in _AutoBox.infos)
    assert _AutoBox.warns == ["Authentication was cancelled."]


def test_ok_without_clicking_enable_installs_nothing(win, monkeypatch):
    calls = []
    _snap(monkeypatch, can_install=True)
    monkeypatch.setattr(actions, "install_udev_rule_pkexec",
                        lambda: calls.append("pkexec") or (True, ""))
    w, cfg, c = win
    _AutoBox.click_text = None            # user just dismissed the dialog
    w.maybe_show_snap_hint()
    assert calls == []


# ---------------------------------------------------------------------------
# Icon library: picking an icon must stick (user-reported, 0.6.0)
# ---------------------------------------------------------------------------
def _editor_with_key(action_type, params, icon_name):
    from fifine_deck.gui.widgets import ActionEditor
    from fifine_deck.model import KeyConfig, Action
    from fifine_deck import assets
    kc = KeyConfig()
    kc.action = Action(action_type, dict(params))
    kc.icon = assets.library_ref(icon_name)
    ed = ActionEditor()
    ed.set_key(kc, 1)
    return ed, kc


@pytest.mark.parametrize("atype,params", [
    ("launch_app", {"command": "obs"}),
    ("volume", {"cmd": "up"}),      # optional-field type: the one that hid bug 2
])
def test_library_icon_choice_is_not_overwritten(qapp, atype, params):
    """Picking an icon in the Library dialog set icon_edit, which re-ran the
    'icon follows the action' logic and instantly restored the action's
    default icon — so choosing any library icon appeared to do nothing."""
    from fifine_deck import assets
    ed, kc = _editor_with_key(atype, params, "home")
    ed.icon_edit.setText(assets.library_ref("star"))     # what _pick_library does
    assert ed.icon_edit.text() == assets.library_ref("star")
    assert kc.icon == assets.library_ref("star")


def test_icon_still_follows_a_changed_action(qapp):
    """The auto-icon feature itself must survive the fix: switching the
    volume sub-command still swaps the (unmodified) library icon."""
    from fifine_deck import assets
    ed, kc = _editor_with_key("volume", {"cmd": "up"}, "volume_up")
    combo = ed.params._params["cmd"]
    combo.setCurrentIndex(combo.findText("mute"))
    assert kc.action.params["cmd"] == "mute"
    assert kc.icon == assets.library_ref("mute")


def test_on_edit_survives_deselect_during_nested_modal(qapp):
    """get_action() can open a modal (the once-per-session plaintext-password
    warning when no keyring exists) whose nested event loop lets a deck page
    change deselect the key (_kc -> None) mid-edit. _on_edit must re-validate
    after get_action() rather than AttributeError on _kc and drop the edit.
    (maximum-audit regression)"""
    from fifine_deck.model import Action
    ed, kc = _editor_with_key("launch_app", {"command": "obs"}, "home")

    def deselecting_get_action():
        ed._kc = None                  # a deck page switch deselected us mid-modal
        return Action("launch_app", {"command": "obs"})

    ed.params.get_action = deselecting_get_action
    ed._on_edit()                      # pre-fix: AttributeError: NoneType has no 'label'
    assert ed._kc is None              # stayed deselected; the edit was cleanly skipped


def test_on_edit_survives_deselect_during_hold_action_modal(qapp):
    """Wide-audit finding: the earlier fix re-validated after params.get_action()
    but the HOLD editor's get_action() (same plaintext-password modal) ran later,
    unguarded — the same deck page change mid-modal crashed the edit."""
    from fifine_deck.model import Action
    ed, kc = _editor_with_key("launch_app", {"command": "obs"}, "home")

    def deselecting_hold_get_action():
        ed._kc = None                  # page switch lands during the hold modal
        return Action()

    ed.hold_params.get_action = deselecting_hold_get_action
    ed._on_edit()                      # pre-fix: AttributeError on _kc.label
    assert ed._kc is None


def test_custom_file_icon_is_never_auto_replaced(qapp, tmp_path):
    from fifine_deck.gui.widgets import ActionEditor
    from fifine_deck.model import KeyConfig, Action
    custom = str(tmp_path / "mine.png")
    kc = KeyConfig()
    kc.action = Action("volume", {"cmd": "up"})
    kc.icon = custom
    ed = ActionEditor()
    ed.set_key(kc, 1)
    combo = ed.params._params["cmd"]
    combo.setCurrentIndex(combo.findText("mute"))
    assert kc.icon == custom


@pytest.mark.parametrize("atype,params", [
    ("launch_app", {"command": "obs"}),
    ("volume", {"cmd": "up"}),
])
def test_editing_label_does_not_touch_a_chosen_icon(qapp, atype, params):
    from fifine_deck import assets
    ed, kc = _editor_with_key(atype, params, "star")
    ed.label_edit.setText("Streaming")
    assert kc.icon == assets.library_ref("star")
    assert kc.label == "Streaming"


@pytest.mark.parametrize("atype,params", [
    ("launch_app", {"command": "obs"}),
    ("run_command", {"command": "ls"}),
    ("open_url", {"url": "https://x.dev"}),
    ("hotkey", {"keys": "ctrl+c"}),
    ("text", {"text": "hi"}),
    ("media", {"cmd": "play-pause"}),
    ("volume", {"cmd": "up"}),          # has an optional "step" field
    ("brightness", {"mode": "up"}),     # has an optional "value" field
    ("close_app", {"target": "obs"}),
    ("goto_page", {"page": "2"}),
    ("next_page", {}),
    ("sleep_screen", {}),
])
def test_first_library_pick_sticks_for_every_action_type(qapp, atype, params):
    """The FIRST pick after selecting a key is the case that broke: the editor
    materializes every field of an action type, so a stored action with
    optional fields omitted looked 'changed' on the first edit and the icon
    was replaced by the action default. Cover every type, first pick."""
    from fifine_deck.gui.widgets import ActionEditor
    from fifine_deck.model import KeyConfig, Action
    from fifine_deck import assets
    kc = KeyConfig()
    kc.action = Action(atype, dict(params))
    kc.icon = assets.library_ref("home")
    ed = ActionEditor()
    ed.set_key(kc, 1)
    ed.icon_edit.setText(assets.library_ref("star"))     # first pick
    assert kc.icon == assets.library_ref("star"), f"{atype}: first pick reverted"
    # action untouched — type AND every original param (the old type-only
    # assertion was blind to param rewrites; audit finding)
    assert kc.action.type == atype
    for k, v in params.items():
        assert kc.action.params.get(k) == v


def test_consecutive_library_picks_all_stick(qapp):
    from fifine_deck.gui.widgets import ActionEditor
    from fifine_deck.model import KeyConfig, Action
    from fifine_deck import assets
    kc = KeyConfig()
    kc.action = Action("volume", {"cmd": "up"})
    kc.icon = assets.library_ref("volume_up")
    ed = ActionEditor()
    ed.set_key(kc, 1)
    for name in ("star", "folder", "web", "lock"):
        ed.icon_edit.setText(assets.library_ref(name))
        assert kc.icon == assets.library_ref(name), f"pick {name} reverted"


# ===========================================================================
# Editor-audit regressions (pre-0.6.2 round: 33 confirmed findings)
# ===========================================================================
from fifine_deck import assets as _assets                   # noqa: E402
from fifine_deck.model import Action, KeyConfig, Page       # noqa: E402


def _pick_from_real_library_dialog(monkeypatch, editor, avoid=""):
    """Drive editor._pick_library() through a REAL IconLibraryDialog, clicking
    a real tile button (audit: the old tests only simulated the picker with
    icon_edit.setText, so the dialog path itself was never executed)."""
    from PyQt6.QtWidgets import QToolButton
    from fifine_deck.gui import widgets as wid
    picked = {}

    class Driver(wid.IconLibraryDialog):
        def exec(self):
            for b in self.findChildren(QToolButton):
                b.click()                      # real tile: sets chosen + accept
                if self.chosen != avoid:
                    break
            picked["icon"] = self.chosen
            return 1

    monkeypatch.setattr(wid, "IconLibraryDialog", Driver)
    editor._pick_library()
    return picked["icon"]


def test_real_dialog_pick_survives_typing_the_command(win, monkeypatch):
    """THE user-reported bug, third form (critical audit finding): pick an
    icon in the Library dialog, then type the command — the natural order.
    Asserted end-to-end: real dialog, model, and the bytes on the device."""
    from fifine_deck import rendering as R
    w, cfg, c = win
    dev = MockDevice()
    assert c._setup_device(dev)
    w._on_action_dropped(1, "launch_app")
    w._on_key_selected(1)
    kc = c.page().key(1)
    icon = _pick_from_real_library_dialog(monkeypatch, w.editor, avoid=kc.icon)
    assert kc.icon == icon
    w.editor.params._params["command"].setText("gimp")
    assert kc.icon == icon, "typing the command reverted the picked icon"
    assert kc.action.params["command"] == "gimp"
    expected = R.render_key(dev.KEY_PIXEL_WIDTH, kc.label, icon,
                            kc.bg_color, kc.text_color)
    assert dev.key_images[1].tobytes() == expected.tobytes(), \
        "device shows a different icon than the one picked"


@pytest.mark.parametrize("atype,param,val", [
    ("launch_app", "command", "firefox"),
    ("run_command", "command", "ls -la"),
    ("open_url", "url", "https://x.dev"),
    ("hotkey", "keys", "ctrl+alt+t"),
    ("close_app", "target", "obs"),
    ("volume", "step", "7"),
    ("brightness", "value", "15"),
    ("goto_page", "page", "2"),
    ("monitor", "interval", "5"),
])
def test_picked_icon_survives_param_edits_for_every_type(qapp, atype, param, val):
    from fifine_deck.gui.widgets import ActionEditor
    kc = KeyConfig()
    kc.action = Action(atype, {})
    kc.icon = _assets.library_ref("heart") or _assets.library_ref("star")
    picked = kc.icon
    ed = ActionEditor()
    ed.set_key(kc, 1)
    widget = ed.params._params[param]
    if hasattr(widget, "setPlainText"):
        widget.setPlainText(val)
    elif hasattr(widget, "setText"):
        widget.setText(val)
    else:
        widget.setCurrentText(val)
    assert kc.icon == picked, f"{atype}: editing '{param}' reverted the icon"


def test_second_drop_reskins_an_auto_identity(win):
    """An untouched auto icon/label must follow a second dropped action; the
    old `not kc.icon` guard kept the first action's identity forever."""
    w, cfg, c = win
    w._on_action_dropped(2, "volume")
    kc = c.page().key(2)
    assert (kc.icon, kc.label) == (_assets.library_ref("volume_up"), "Volume")
    w._on_action_dropped(2, "media")
    assert kc.action.type == "media"
    assert kc.icon == _assets.library_ref("play")
    assert kc.label == "Media"


def test_user_identity_survives_a_second_drop(win):
    w, cfg, c = win
    w._on_action_dropped(2, "volume")
    kc = c.page().key(2)
    kc.icon = "/home/me/custom.png"
    kc.label = "My Key"
    w._on_action_dropped(2, "media")
    assert kc.action.type == "media"
    assert kc.icon == "/home/me/custom.png"
    assert kc.label == "My Key"


def test_cleared_icon_stays_cleared(qapp):
    """Clearing the icon with the × is a choice; the next action edit used to
    resurrect the auto icon (audit finding)."""
    from fifine_deck.gui.widgets import ActionEditor
    kc = KeyConfig()
    kc.action = Action("volume", {"cmd": "up"})
    kc.icon = _assets.library_ref("volume_up")
    ed = ActionEditor()
    ed.set_key(kc, 1)
    ed.icon_edit.setText("")                       # the × button does this
    assert kc.icon == ""
    combo = ed.params._params["cmd"]
    combo.setCurrentIndex(combo.findText("mute"))  # action edit afterwards
    assert kc.icon == "", "auto icon came back after an explicit clear"


def test_auto_icon_clears_when_action_has_no_default(qapp):
    """Switching an auto-skinned key to an action with no default icon
    (monitor) must not leave the previous action's icon behind."""
    from fifine_deck.gui.widgets import ActionEditor
    kc = KeyConfig()
    kc.action = Action("volume", {"cmd": "up"})
    kc.icon = _assets.library_ref("volume_up")      # untouched auto icon
    ed = ActionEditor()
    ed.set_key(kc, 1)
    tc = ed.params.type_combo
    tc.setCurrentIndex(tc.findData("monitor"))
    assert kc.action.type == "monitor"
    assert kc.icon == "", f"stale auto icon left behind: {kc.icon!r}"


def test_selecting_a_password_key_has_no_side_effects(qapp, monkeypatch):
    """set_key baselines the action; for password keys that used to write the
    keyring and could pop the cleartext modal on mere SELECTION."""
    from fifine_deck import secret_store
    from fifine_deck.gui import widgets as wid
    from fifine_deck.gui.widgets import ActionEditor
    calls = []
    monkeypatch.setattr(secret_store, "store",
                        lambda *a: calls.append(a) or True)
    monkeypatch.setattr(secret_store, "new_id", lambda: "sid-new")
    monkeypatch.setattr(wid, "_PLAINTEXT_WARNED", False)
    kc = KeyConfig()
    kc.action = Action("password", {"password": "hunter2"})
    ed = ActionEditor()
    ed.set_key(kc, 1)                               # selection only
    assert calls == [], "selection wrote to the keyring"
    assert wid._PLAINTEXT_WARNED is False
    # …while a real edit still stores:
    ed.params._params["password"].setText("hunter3")
    assert calls, "a real edit no longer reaches the keyring"


def test_unknown_choice_value_round_trips(qapp):
    """A stored combo value this build doesn't know (config from a newer
    version) used to be silently replaced by the first option."""
    from fifine_deck.gui.widgets import ActionEditor
    kc = KeyConfig()
    kc.action = Action("media", {"cmd": "chapter-next"})   # future value
    ed = ActionEditor()
    ed.set_key(kc, 1)
    ed.label_edit.setText("edited")                        # unrelated edit
    assert kc.action.params["cmd"] == "chapter-next"


def test_unknown_action_type_round_trips(qapp):
    """An action type from a newer build must survive unrelated edits, not be
    downgraded to 'none' with its params destroyed."""
    from fifine_deck.gui.widgets import ActionEditor
    kc = KeyConfig()
    kc.action = Action("hologram", {"depth": "3"})         # future type
    ed = ActionEditor()
    ed.set_key(kc, 1)
    ed.label_edit.setText("edited")
    assert kc.action.type == "hologram"
    assert kc.action.params == {"depth": "3"}


def test_deleted_profile_target_is_preserved(win):
    """A switch_profile key whose target was deleted used to snap to the
    first profile on any unrelated edit."""
    w, cfg, c = win
    kc = c.page().key(5)
    kc.action = Action("switch_profile", {"profile_id": "gone-123"})
    w._on_key_selected(5)
    w.editor.label_edit.setText("edited")
    assert kc.action.params["profile_id"] == "gone-123"


def test_dropped_switch_profile_key_works_immediately(win):
    """The drop used to store empty params, making the key a no-op until an
    unrelated edit materialized the combo's selection."""
    w, cfg, c = win
    w._on_action_dropped(6, "switch_profile")
    kc = c.page().key(6)
    assert kc.action.params.get("profile_id") == cfg.profiles[0].id


def test_import_preserves_snap_hint_dismissed(win, monkeypatch, tmp_path):
    import json as _json
    w, cfg, c = win
    donor = DeckConfig()
    donor.snap_hint_dismissed = True
    path = tmp_path / "donor.json"
    path.write_text(_json.dumps(donor.to_dict()))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._import_config()
    assert cfg.snap_hint_dismissed is True


def test_import_preserves_sleep_with_screen(win, monkeypatch, tmp_path):
    """The import in-place copy must carry sleep_with_screen; it was omitted, so
    an imported config's setting was discarded, the OLD value was re-saved to
    disk (lossy export->import), and live deck blanking used the wrong boolean.
    Also re-sync the menu action. (maximum-audit regression)"""
    import json as _json
    w, cfg, c = win
    assert cfg.sleep_with_screen is True          # default
    donor = DeckConfig()
    donor.sleep_with_screen = False
    path = tmp_path / "donor.json"
    path.write_text(_json.dumps(donor.to_dict()))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._import_config()
    assert cfg.sleep_with_screen is False         # imported value applied
    assert w.sleep_act.isChecked() is False        # ...and the menu re-synced


def test_double_click_created_folder_is_queued_for_save(win):
    w, cfg, c = win
    kc = c.page().key(7)
    kc.action = Action("open_folder", {})
    assert kc.folder is None
    w._on_open_folder(7)
    assert kc.folder is not None
    assert w._save_timer.isActive(), "folder content created but never saved"


def test_undecodable_gif_falls_back_to_a_static_render(tmp_path):
    """A file named .gif that can't be decoded used to freeze the key forever:
    marked animated, never painted (audit finding)."""
    bad = tmp_path / "broken.gif"
    bad.write_bytes(b"this is not a gif at all")

    class GifRejectingDevice(MockDevice):
        def set_key_gif(self, index, path):
            return -1                       # what the backend really returns

    cfg = DeckConfig()
    kc = cfg.active_profile().pages[0].key(1)
    kc.icon = str(bad)
    kc.label = "X"
    c = DeckController(cfg)
    dev = GifRejectingDevice()
    try:
        assert c._setup_device(dev)
        assert 1 in dev.key_images, "key never painted after gif failure"
        assert 1 not in c._gif_keys, "failed gif still registered as animated"
    finally:
        c.stop()


def test_stale_monitor_frame_for_another_page_is_dropped(win):
    from PIL import Image
    w, cfg, c = win
    kc = c.page().key(3)
    kc.action = Action("monitor", {"metric": "cpu"})
    applied = []
    w.buttons[3].setIcon = lambda *a: applied.append(a)     # record repaints
    img = Image.new("RGB", (64, 64))
    w._on_monitor_image(3, img, "some-other-page-id")
    assert applied == [], "frame for another page repainted the preview"
    w._on_monitor_image(3, img, c.page().id)
    assert applied, "frame for the current page was wrongly dropped"


def test_drop_from_a_stale_page_is_rejected(win):
    """The drag payload carries the page it started on; a drop landing after
    a mid-drag page switch must not rearrange the new page (audit finding)."""
    from PyQt6.QtCore import QMimeData
    from fifine_deck.gui.widgets import MIME_KEY

    w, cfg, c = win
    moved = []
    w.buttons[2].keyMoved.connect(lambda s, d: moved.append((s, d)))

    class Ev:
        def __init__(self, mime): self._m = mime
        def mimeData(self): return self._m
        def acceptProposedAction(self): pass
        def ignore(self): pass

    stale = QMimeData()
    stale.setData(MIME_KEY, b"1:not-the-current-page")
    w.buttons[2].dropEvent(Ev(stale))
    assert moved == []

    fresh = QMimeData()
    fresh.setData(MIME_KEY, f"1:{c.page().id}".encode())
    w.buttons[2].dropEvent(Ev(fresh))
    assert moved == [(1, 2)]


def test_autosave_failure_is_visible_and_quit_still_stops(win, monkeypatch):
    w, cfg, c = win
    def boom(path=None):
        raise OSError("disk full")
    monkeypatch.setattr(cfg, "save", boom)
    w._autosave()                                   # must not raise
    assert "Could not save" in w.statusBar().currentMessage()
    stopped = []
    monkeypatch.setattr(c, "stop", lambda: stopped.append(1))
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: None))
    w._quit()                                       # must not raise either
    assert stopped, "quit aborted before stopping the controller"


# -- autostart toggle (0.7.0) -------------------------------------------------

def test_autostart_toggle_reads_the_entry_file(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(mw, "QMessageBox", _AutoBox)   # dialogs must not block
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from fifine_deck.app import autostart_file
    cfg = DeckConfig()
    c = DeckController(cfg)
    w = mw.MainWindow(cfg, c)
    try:
        assert not w.autostart_act.isChecked()    # no entry file yet
    finally:
        w.close(); c.stop(); QApplication.processEvents()
    import os as _os
    _os.makedirs(_os.path.dirname(autostart_file()), exist_ok=True)
    open(autostart_file(), "w").write("[Desktop Entry]\n")
    cfg2 = DeckConfig()
    c2 = DeckController(cfg2)
    w2 = mw.MainWindow(cfg2, c2)
    try:
        assert w2.autostart_act.isChecked()
    finally:
        w2.close(); c2.stop(); QApplication.processEvents()


# -- hold action editor (0.8.0) ----------------------------------------------

def test_hold_action_edits_reach_the_model_and_survive_clear(win):
    w, cfg, c = win
    w._on_action_dropped(1, "launch_app")
    kc = c.page().key(1)
    ed = w.editor
    combo = ed.hold_params.type_combo
    idx = combo.findData("hotkey") if combo.findData("hotkey") >= 0 else None
    if idx is None:                       # combo stores labels, find by text
        from fifine_deck.actions import ACTION_TYPES
        idx = combo.findText(ACTION_TYPES["hotkey"]["label"])
    assert idx >= 0
    combo.setCurrentIndex(idx)
    assert kc.hold_action.type == "hotkey"
    assert kc.action.type == "launch_app"          # primary untouched
    keys_widget = ed.hold_params._params.get("keys")
    keys_widget.setText("ctrl+shift+m")
    assert kc.hold_action.params.get("keys") == "ctrl+shift+m"
    # a hold edit must not disturb the primary icon (provenance rule)
    icon_before = kc.icon
    combo.setCurrentIndex(combo.findText(ACTION_TYPES["media"]["label"])
                          if combo.findData("media") < 0 else combo.findData("media"))
    assert kc.icon == icon_before
    ed._clear_key()
    assert kc.hold_action.type == "none"


def test_hold_editor_excludes_monitor_and_open_folder(win):
    w, cfg, c = win
    w._on_action_dropped(2, "launch_app")
    ed = w.editor
    from fifine_deck.actions import ACTION_TYPES
    labels = [ed.hold_params.type_combo.itemText(i)
              for i in range(ed.hold_params.type_combo.count())]
    assert ACTION_TYPES["monitor"]["label"] not in labels
    assert ACTION_TYPES["open_folder"]["label"] not in labels
    assert ACTION_TYPES["folder_back"]["label"] in labels   # hold-to-go-back


def test_color_picker_never_uses_the_native_dialog(win, monkeypatch):
    """The native color chooser ignores the dark stylesheet (user report:
    white window, unreadable). The pick must construct Qt's own dialog with
    non-native FORCED on the instance and the dark stylesheet stamped on."""
    w, cfg, c = win
    w._on_action_dropped(3, "launch_app")
    from fifine_deck.gui import widgets as wg
    seen = {}
    orig_exec = wg.QColorDialog.exec

    def fake_exec(dlg):
        seen["non_native"] = dlg.testOption(
            wg.QColorDialog.ColorDialogOption.DontUseNativeDialog)
        seen["styled"] = bool(dlg.styleSheet())
        return 0                              # cancelled -> no change
    monkeypatch.setattr(wg.QColorDialog, "exec", fake_exec)
    w.editor.bg_btn._pick()
    assert seen["non_native"] is True
    assert seen["styled"] is True


# -- 0.8.1 audit regressions --------------------------------------------------

def test_deleting_the_viewed_first_page_unbinds_the_editor(win):
    """0.8.1 audit (high): deleting the currently-viewed page while it is
    index 0 left (container, page_index) unchanged, so the async resync saw
    "no change" and never cleared the editor — every subsequent edit went
    into the deleted Page's objects and silently vanished on restart."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()
    assert c.page_index == 0                     # viewing the first page
    doomed = cont.pages[0]
    w._on_key_selected(1)                        # editor bound to its key 1
    assert w.selected_index == 1
    w._del_page()
    assert doomed not in cont.pages              # the page is really gone
    assert w.selected_index is None              # editor unbound...
    w._on_editor_changed()                       # ...so a stray edit is a no-op
    assert 1 not in cont.pages[0].keys           # nothing materialized anywhere


def test_export_config_is_private(tmp_path, win, monkeypatch):
    """0.8.1 audit: the config can hold a plaintext password (no-keyring
    fallback). DeckConfig.save keeps it 0600 — the export dialog wrote the
    same data with the default umask, typically 0644."""
    w, cfg, c = win
    out = tmp_path / "export.json"
    monkeypatch.setattr(mw.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(out), "JSON (*.json)")))
    w._export_config()
    assert out.exists()
    assert (out.stat().st_mode & 0o777) == 0o600


def test_unknown_action_type_does_not_pollute_other_keys(qapp):
    """0.8.1 audit: the entry set_action injects for an unknown/excluded
    action type stayed in the SHARED type combo forever, offering the type
    on every later-edited key — and choosing it there slipped past the
    unknown-type guard and stored a dead Action(type, {})."""
    from fifine_deck.gui.widgets import ActionParamsWidget
    from fifine_deck.model import Action

    ed = ActionParamsWidget()
    base = ed.type_combo.count()
    ed.set_action(Action("from_the_future", {"x": 1}))
    assert ed.type_combo.count() == base + 1     # visible for THIS key
    assert ed.get_action(peek=True).params == {"x": 1}   # round-trips verbatim
    ed.set_action(Action("from_the_future", {"x": 1}))   # same key again
    assert ed.type_combo.count() == base + 1     # no duplicates
    ed.set_action(Action("hotkey", {"keys": "ctrl+c"}))  # a different key
    assert ed.type_combo.count() == base         # injected entry withdrawn
    assert ed.type_combo.findData("from_the_future") == -1


def test_clearing_the_editor_blanks_every_field(win):
    """0.10.0: clear() only greyed the panel and swapped the header to "No key
    selected" — the label, icon, colours and both action combos still showed
    the last key's settings, so a deselected editor read as if that key were
    still selected."""
    w, cfg, c = win
    from fifine_deck.model import Action, KeyConfig
    kc = cfg.active_profile().pages[0].key(1)
    kc.label = "Prev"
    kc.icon = "lib:prev_page"
    kc.bg_color = "#123456"
    kc.action = Action("prev_page", {})
    kc.hold_action = Action("next_page", {})
    w._on_key_selected(1)
    ed = w.editor
    assert ed.label_edit.text() == "Prev"        # populated by the selection

    ed.clear()

    default = KeyConfig()
    assert ed.title.text() == "No key selected"
    assert not ed.isEnabled()
    assert ed.label_edit.text() == default.label
    assert ed.icon_edit.text() == default.icon
    assert ed.bg_btn.color().lower() == default.bg_color.lower()
    assert ed.fg_btn.color().lower() == default.text_color.lower()
    assert ed.params.get_action(peek=True).type == "none"
    assert ed.hold_params.get_action(peek=True).type == "none"


def test_clearing_the_editor_does_not_write_to_the_last_key(win):
    """The blanking in clear() must not look like an edit: _kc is dropped
    first, and _building suppresses the textChanged/changed cascade."""
    w, cfg, c = win
    from fifine_deck.model import Action
    kc = cfg.active_profile().pages[0].key(1)
    kc.label = "Prev"
    kc.action = Action("prev_page", {})
    w._on_key_selected(1)

    w.editor.clear()
    QApplication.processEvents()

    assert kc.label == "Prev"                    # untouched by the blanking
    assert kc.action.type == "prev_page"


def test_key_grid_rows_are_packed_at_the_layout_spacing(win):
    """0.10.0: the deck panel was stretched to fill the whole central area and
    QGridLayout handed the slack to the rows, so the key rows drifted apart
    into large empty bands. The panel is aligned, not stretched, so rows sit
    exactly one button + one spacing apart."""
    from fifine_deck.device import DEVICE_PROFILE
    w, cfg, c = win
    w.resize(1600, 1200)                         # far taller than the panel needs
    w.show()                                     # nothing is laid out until shown
    QApplication.processEvents()

    cols = DEVICE_PROFILE["cols"]
    tops = sorted({w.buttons[i].geometry().top() for i in w.buttons})
    assert len(tops) > 1, "expected a multi-row device profile"
    btn_h = w.buttons[1].height()
    expected = btn_h + w.grid.verticalSpacing()
    assert all(b - a == expected for a, b in zip(tops, tops[1:]))
    # and the panel itself is only as tall as its content
    rows = -(-DEVICE_PROFILE["key_count"] // cols)
    m = w.grid.contentsMargins()
    assert w.grid_host.height() == (rows * btn_h
                                    + (rows - 1) * w.grid.verticalSpacing()
                                    + m.top() + m.bottom())


def test_deselect_also_unchecks_the_key_button(win):
    """0.10.0 audit: every deselect path cleared the editor but left the key
    button drawn with its blue :checked border, so the grid claimed a key was
    selected while the panel said "No key selected" — the same contradiction
    0.10.0 fixes inside the panel, one widget over."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()

    w._on_key_selected(3)
    assert w.buttons[3].isChecked()

    w._on_page_selected(1)                       # switch page out from under it

    assert not w.buttons[3].isChecked(), "key button still drawn as selected"
    assert w.selected_index is None
    assert w.editor.title.text() == "No key selected"


def test_every_deselect_path_leaves_no_half_state(win):
    """The four callers must all go through _deselect: two of them used to
    leave selected_index pointing at the old key."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()

    for label, act in (("page switch", lambda: w._on_page_selected(1)),
                       ("external page change", w._on_external_page_change),
                       ("delete page", w._del_page)):
        cont.pages[:] = cont.pages[:2] or [Page(name="P1"), Page(name="P2")]
        while len(cont.pages) < 2:
            cont.pages.append(Page(name="P2"))
        w._reload_pages()
        w._on_key_selected(2)
        w._last_page_key = None                  # make the resync see a change
        act()
        assert w.selected_index is None, f"{label}: selected_index left stale"
        assert not any(b.isChecked() for b in w.buttons.values()), \
            f"{label}: a key button is still checked"


def test_action_drop_after_a_mid_drag_page_change_is_rejected(win):
    """0.10.0 audit: QDrag.exec runs a nested event loop, so a deck page change
    lands mid-drag. The key-MOVE payload is stamped with its origin page and
    rejected on mismatch; the catalog-ACTION payload was not, so a drop aimed
    at page 1's key 3 rewrote page 2's key 3 — clobbering its action while
    leaving its old label, then autosaving 600 ms later."""
    from PyQt6.QtCore import QMimeData, QPointF, Qt
    from PyQt6.QtGui import QDropEvent
    from fifine_deck.model import Action, Page
    from fifine_deck.gui import widgets as wdg
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()

    victim = cont.pages[1].key(3)
    victim.label = "Undo"
    victim.action = Action("hotkey", {"keys": "ctrl+z"})

    # payload stamped on page 1, delivered while page 2 is current
    page1_id = cont.pages[0].id
    md = QMimeData()
    md.setData(wdg.MIME_ACTION, f"run_command:{page1_id}".encode())
    w._on_page_selected(1)
    assert w._page().id == cont.pages[1].id

    ev = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, md,
                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    w.buttons[3].dropEvent(ev)

    assert victim.action.type == "hotkey", "wrong page's key was overwritten"
    assert victim.action.params.get("keys") == "ctrl+z"
    assert victim.label == "Undo"


def test_action_drop_on_the_page_it_started_on_still_applies(win):
    """The guard must not break the normal case."""
    from PyQt6.QtCore import QMimeData, QPointF, Qt
    from PyQt6.QtGui import QDropEvent
    from fifine_deck.gui import widgets as wdg
    w, cfg, c = win
    md = QMimeData()
    md.setData(wdg.MIME_ACTION, f"run_command:{w._page().id}".encode())
    ev = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, md,
                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    w.buttons[4].dropEvent(ev)
    assert w._page().key(4).action.type == "run_command"


def test_reorder_dialogs_do_not_leak(win, monkeypatch):
    """0.10.0 audit: ReorderDialog is parented to the long-lived MainWindow and
    was never deleteLater()d, on either the OK or the Cancel path — the leak
    already fixed for IconLibraryDialog and QColorDialog."""
    from PyQt6.QtWidgets import QDialog
    from fifine_deck.model import Page, Profile
    from fifine_deck.gui import main_window as mwmod
    w, cfg, c = win
    cfg.active_profile().pages.append(Page(name="P2"))
    cfg.profiles.append(Profile(name="Second"))
    w._reload_pages()

    monkeypatch.setattr(mwmod.ReorderDialog, "exec", lambda self: 0)   # Cancel
    for _ in range(5):
        w._reorder_pages()
        w._reorder_profiles()
    QApplication.sendPostedEvents(None, 52)      # QEvent.Type.DeferredDelete
    QApplication.processEvents()
    assert w.findChildren(QDialog) == []


def test_icon_picked_after_a_deselect_is_reported_not_silently_dropped(win, monkeypatch):
    """0.10.0 audit: the pickers run nested event loops, so a deck page change
    can deselect the key while one is open. The path was then written into the
    field and applied to nothing — silently discarded, and left sitting in an
    otherwise blank "No key selected" panel."""
    from fifine_deck.gui import widgets as wdg
    w, cfg, c = win
    # The editor lives in widgets, so it is THAT module's QMessageBox that must
    # be stubbed; the fixture only patches main_window's, and the real static
    # helper would open a modal and block the run forever.
    monkeypatch.setattr(wdg, "QMessageBox", _AutoBox)
    w._on_key_selected(1)
    w.editor.clear()                             # what the page change does

    _AutoBox.infos = []
    w.editor._apply_picked_icon("/tmp/some-icon.png")

    assert w.editor.icon_edit.text() == "", "phantom icon left in a blank panel"
    assert _AutoBox.infos, "the discarded pick was not reported to the user"


def test_icon_picked_with_a_key_still_selected_applies(win, monkeypatch):
    """The guard must not break the normal pick."""
    from fifine_deck.gui import widgets as wdg
    w, cfg, c = win
    monkeypatch.setattr(wdg, "QMessageBox", _AutoBox)
    w._on_key_selected(1)
    w.editor._apply_picked_icon("/tmp/some-icon.png")
    assert w.editor.icon_edit.text() == "/tmp/some-icon.png"
    assert cfg.active_profile().pages[0].key(1).icon == "/tmp/some-icon.png"


def test_deck_side_brightness_resyncs_the_slider_without_a_feedback_loop(win):
    """0.10.0 audit: controller.set_brightness had no callback, so a deck
    brightness key left the slider stale — and the next one-step nudge of that
    slider slammed the device back to the stale value. The deck path also never
    queued a save, so the value was lost on restart."""
    w, cfg, c = win
    w.bright.setValue(100)
    w._save_timer.stop()

    c.set_brightness(60)                         # what a deck brightness key does
    QApplication.processEvents()

    assert w.bright.value() == 60, "slider did not follow the deck"
    assert cfg.brightness == 60
    assert w._save_timer.isActive(), "deck-set brightness was never queued for save"

    # and the resync must not have re-entered _on_brightness and pushed back
    seen = []
    w.bright.valueChanged.connect(lambda v: seen.append(v))
    c.set_brightness(55)
    QApplication.processEvents()
    assert seen == [], f"resync re-emitted valueChanged: {seen}"
    assert cfg.brightness == 55


def test_export_warns_when_the_config_carries_a_cleartext_password(win, monkeypatch, tmp_path):
    """0.10.2 audit: with no keyring available a password is stored in the
    config in plain text, and to_dict copies params verbatim — so Export writes
    the secret readable. 0600 protects other users of THIS machine, but an
    export exists to be moved elsewhere, where the mode does not follow it."""
    from fifine_deck.model import Action
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = Action("password", {"password": "hunter2"})

    out = tmp_path / "exported.json"
    monkeypatch.setattr(mw.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(out), "")))
    _AutoBox.questions = []
    _AutoBox.answer = QMessageBox.StandardButton.No     # user declines

    w._export_config()

    assert _AutoBox.questions, "exported a cleartext password with no warning"
    assert "plain text" in _AutoBox.questions[0]
    assert not out.exists(), "declining the warning still wrote the file"


def test_export_without_a_password_asks_nothing(win, monkeypatch, tmp_path):
    """The warning must be conditional, or every export nags."""
    w, cfg, c = win
    out = tmp_path / "exported.json"
    monkeypatch.setattr(mw.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(out), "")))
    _AutoBox.questions = []

    w._export_config()

    assert _AutoBox.questions == []
    assert out.exists()


def test_cleartext_scan_reaches_folders_hold_actions_and_knobs(win):
    """A secret anywhere lands in the same exported file, so the scan has to
    cover every slot — not just top-level key actions."""
    from fifine_deck.model import Action, Folder, KnobConfig
    w, cfg, c = win
    page = cfg.active_profile().pages[0]
    assert not w._config_has_cleartext_password()

    page.key(1).hold_action = Action("password", {"password": "x"})
    assert w._config_has_cleartext_password(), "hold action missed"
    page.key(1).hold_action = Action()

    fld = Folder(name="F")
    fld.pages[0].key(2).action = Action("password", {"password": "x"})
    page.key(3).folder = fld
    assert w._config_has_cleartext_password(), "folder missed"
    page.key(3).folder = None

    kn = KnobConfig()
    kn.press = Action("password", {"password": "x"})
    page.knobs[1] = kn
    assert w._config_has_cleartext_password(), "knob missed"
    page.knobs.clear()

    # The shape the app ACTUALLY writes: _StepRow.value() produces
    # {"action": {...}, "delay": N}, and actions.execute reads it back as
    # step.get("action", step). The first version of this test invented a bare
    # {"type":..., "params":...} step, which matched the buggy scan and
    # certified the broken path — the export warning did not fire for a real
    # multi-action password.
    page.key(4).action = Action("multi", {"steps": [
        {"action": {"type": "password", "params": {"password": "x"}}, "delay": 0}]})
    assert w._config_has_cleartext_password(), "multi-action step missed"
    page.key(4).action = Action()

    # nested one level deeper, since a step may itself be a multi-action
    page.key(5).action = Action("multi", {"steps": [
        {"action": {"type": "multi", "params": {"steps": [
            {"action": {"type": "password", "params": {"password": "x"}}, "delay": 0}]}},
         "delay": 0}]})
    assert w._config_has_cleartext_password(), "nested multi-action step missed"


def test_delegated_autostart_applies_even_when_the_menu_state_is_stale(win, tmp_path, monkeypatch):
    """0.10.2 audit: the CLI delegated to the running GUI, which called
    setChecked() — and that emits toggled, and therefore writes the file, only
    when the value CHANGES. The value is a snapshot from window construction, so
    if the entry was removed behind the GUI's back, --enable-autostart changed
    nothing while the CLI printed success."""
    from fifine_deck import app as fapp
    w, cfg, c = win
    entry = tmp_path / "autostart" / "fifine-control-deck.desktop"
    monkeypatch.setattr(fapp, "autostart_file", lambda: str(entry))

    # Make the menu believe autostart is on WITHOUT writing the file — that is
    # the stale snapshot. A plain setChecked would fire toggled and create it,
    # which is exactly the state we need to not have.
    w.autostart_act.blockSignals(True)
    w.autostart_act.setChecked(True)
    w.autostart_act.blockSignals(False)
    assert not entry.exists()               # GUI says on, disk says otherwise

    assert w.apply_autostart(True) is True
    assert entry.exists(), "the stale menu state swallowed the request"
    assert w.autostart_act.isChecked() is True

    assert w.apply_autostart(False) is True
    assert not entry.exists()
    assert w.autostart_act.isChecked() is False


# -- destructive edits must ask ---------------------------------------------

def _stock_folder_key(w, cfg, index=1, label="Work"):
    """A key holding a folder with a page and a configured key inside it."""
    kc = cfg.active_profile().pages[0].key(index)
    kc.label = label
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    inner = kc.folder.pages[0].key(1)
    inner.label = "Inner"
    inner.action = mw.Action("launch_app", {"command": "gimp"})
    return kc


def test_deleting_a_page_with_work_on_it_asks_first(win):
    """A misclick on the 32 px "–" must not silently destroy a page, its keys,
    and any folder tree hanging off it. _del_profile beside it already asks."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()
    _stock_folder_key(w, cfg)
    doomed = cont.pages[0]

    _AutoBox.answer = QMessageBox.StandardButton.No
    w._del_page()
    assert doomed in cont.pages, "declining the confirmation deleted it anyway"
    assert _AutoBox.questions, "a page with keys on it was deleted without asking"
    # the prompt has to say what is at stake, or it is just a speed bump
    text = _AutoBox.questions[-1]
    assert "configured key" in text
    assert "Work" in text and "Inner" not in text     # names the folder, not its guts

    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._del_page()
    assert doomed not in cont.pages


def test_deleting_an_untouched_page_does_not_nag(win):
    """Adding and removing empty pages while experimenting must stay free."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()
    _AutoBox.questions = []
    _AutoBox.answer = QMessageBox.StandardButton.No     # would cancel if asked
    w._del_page()
    assert len(cont.pages) == 1, "an empty page needed a confirmation"
    assert not _AutoBox.questions


def test_the_page_prompt_counts_a_nested_folder_tree(win):
    """What a folder holds is invisible from the page, so the prompt counts
    through every level rather than saying "and a folder"."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages.append(Page(name="P2"))
    w._reload_pages()
    kc = _stock_folder_key(w, cfg)
    deep = kc.folder.pages[0].key(2)
    deep.action = mw.Action("open_folder", {})
    w._ensure_folder(deep)
    deep.folder.pages[0].key(1).action = mw.Action("launch_app", {"command": "x"})

    _AutoBox.answer = QMessageBox.StandardButton.No
    w._del_page()
    text = _AutoBox.questions[-1]
    assert "3 keys" in text, f"nested keys not counted: {text!r}"


# -- import must not destroy what it promised to keep -------------------------

def _import_from(w, monkeypatch, tmp_path, name, marker):
    """Write a one-profile config to disk and import it through the GUI."""
    src = tmp_path / name
    other = DeckConfig()
    other.active_profile().name = marker
    other.save(str(src))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(src), "")))
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._import_config()


def test_a_second_import_keeps_the_first_ones_backup(win, monkeypatch, tmp_path):
    """The backup path was fixed, so import #2 overwrote import #1's backup —
    which held the only copy of the configuration the user actually built."""
    from fifine_deck.model import CONFIG_PATH
    w, cfg, c = win
    cfg.active_profile().name = "MY ORIGINAL WORK"

    _import_from(w, monkeypatch, tmp_path, "a.json", "FRIEND A")
    _import_from(w, monkeypatch, tmp_path, "b.json", "FRIEND B")

    kept = []
    for p in (CONFIG_PATH + ".bak", CONFIG_PATH + ".bak.2"):
        if os.path.exists(p):
            kept.append(DeckConfig.load(p).active_profile().name)
    assert "MY ORIGINAL WORK" in kept, f"the original is unrecoverable: {kept}"


def test_a_failed_backup_cancels_the_import(win, monkeypatch, tmp_path):
    """The dialog promises a backup. Swallowing the failure and replacing the
    config anyway is the one outcome the user did not agree to."""
    w, cfg, c = win
    cfg.active_profile().name = "KEEP ME"
    real_save = DeckConfig.save

    def save(self, path=None):
        if path is not None and ".bak" in str(path):
            raise OSError("No space left on device")
        return real_save(self, path)

    monkeypatch.setattr(DeckConfig, "save", save)
    _import_from(w, monkeypatch, tmp_path, "c.json", "SHOULD NOT LAND")

    assert cfg.active_profile().name == "KEEP ME", "imported despite no backup"
    assert any("could not be backed up" in t for t in _AutoBox.warns), \
        "the failed backup was not reported"


# -- confirmations run a nested event loop; the deck can move under them ------

class _ActingBox(_AutoBox):
    """A question() that does something to the controller BEFORE answering.

    That is exactly what a real modal allows: QMessageBox.question spins a
    nested Qt event loop, and the action worker mutates page_index/_container
    straight from a deck key press without needing Qt's cooperation at all.
    """
    during = None

    @staticmethod
    def question(parent, title, text, *a, **k):
        _AutoBox.questions.append(text)
        if _ActingBox.during:
            _ActingBox.during()
        return _AutoBox.answer


def test_deleting_a_page_deletes_the_one_it_asked_about(win, monkeypatch):
    """0.12.0 regression: the target was re-read AFTER the dialog, so pressing
    "Next page" on the deck while the confirmation was up deleted the page
    after the one named in the prompt, then autosaved it."""
    from fifine_deck.model import Page
    w, cfg, c = win
    cont = cfg.active_profile()
    cont.pages[0].name = "P1"
    cont.pages += [Page(name="P2"), Page(name="P3")]
    _stock_folder_key(w, cfg, index=1, label="Work")     # make P1 worth asking about
    for p in (cont.pages[1], cont.pages[2]):
        p.key(1).label = "x"; p.key(1).action = mw.Action("media", {"cmd": "play"})
    w._reload_pages()
    c.page_index = 1                                     # viewing P2
    doomed = cont.pages[1]

    monkeypatch.setattr(mw, "QMessageBox", _ActingBox)
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    _ActingBox.during = lambda: setattr(c, "page_index", 2)   # deck: next page
    try:
        w._del_page()
    finally:
        _ActingBox.during = None

    names = [p.name for p in cont.pages]
    assert "P2" not in names, f"the page named in the prompt survived: {names}"
    assert "P3" in names, f"a page the user never agreed to delete went: {names}"
    assert doomed not in cont.pages


def test_deleting_a_page_after_leaving_a_folder_does_not_raise(win, monkeypatch):
    """The folder variant: `cont` stayed the folder while page_index became a
    root index, so the delete raised IndexError inside the lock and silently
    did nothing."""
    from fifine_deck.model import Folder, Page
    w, cfg, c = win
    root = cfg.active_profile()
    root.pages += [Page(name="R2"), Page(name="R3"), Page(name="R4")]
    fld = Folder(name="F", pages=[Page(name="F1"), Page(name="F2")])
    for p in fld.pages:
        p.key(1).label = "y"; p.key(1).action = mw.Action("media", {"cmd": "play"})
    # enter the folder FROM a high root index: go_back restores that index,
    # and the folder has only 2 pages, so the stale index is out of range
    root.pages[3].key(2).action = mw.Action("open_folder", {})
    root.pages[3].key(2).folder = fld
    c.page_index = 3
    c.enter_folder(fld)
    c.page_index = 1
    w._reload_pages()

    monkeypatch.setattr(mw, "QMessageBox", _ActingBox)
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    _ActingBox.during = lambda: c.go_back()          # deck: back out of folder
    try:
        w._del_page()                                 # must not raise
    finally:
        _ActingBox.during = None
    assert len(root.pages) == 4, "a root page was deleted from a folder prompt"


def test_clearing_a_key_deselected_mid_prompt_is_a_clean_no_op(win, monkeypatch):
    """0.12.0 regression: the modal let a deck page change deselect the key, so
    _kc became None and the first assignment raised AttributeError -- the user
    confirmed and nothing was cleared, with only a traceback on stderr."""
    w, cfg, c = win
    kc = _stock_folder_key(w, cfg, index=1, label="Work")
    w._on_key_selected(1)
    assert w.editor._kc is kc

    monkeypatch.setattr(wdg, "QMessageBox", _ActingBox)
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    _ActingBox.during = lambda: w.editor.clear()      # what _deselect does
    try:
        w.editor._clear_key()                          # must not raise
    finally:
        _ActingBox.during = None

    assert kc.folder is not None, "cleared a key that was no longer selected"
    assert kc.label == "Work"


def test_deleting_a_page_the_deck_entered_a_folder_on_does_not_orphan_it(win, monkeypatch):
    """Third nested-loop interleaving (the audit's confirmed finding): if the
    deck enters a folder that lives ON the page being deleted while the confirm
    dialog is open, deleting the page orphaned that folder — unreachable from
    the config yet still shown, so edits to it vanished on save. Navigation
    must snap back to root so nothing editable is left dangling."""
    from fifine_deck.model import Page
    w, cfg, c = win
    root = cfg.active_profile()
    root.pages.append(Page(name="P2"))
    w._reload_pages()
    kc = _stock_folder_key(w, cfg, index=1, label="Work")   # folder on page 0
    fld = kc.folder
    c.page_index = 0

    monkeypatch.setattr(mw, "QMessageBox", _ActingBox)
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    # the deck enters the folder that lives on the page being deleted
    _ActingBox.during = lambda: c.enter_folder(fld)
    try:
        w._del_page()
    finally:
        _ActingBox.during = None

    # the folder is gone with its page; the deck must not still be inside it
    def reachable_folders(cont):
        out = set()
        stack = [cont]
        while stack:
            h = stack.pop()
            for pg in getattr(h, "pages", []):
                for k in pg.keys.values():
                    if k.folder is not None:
                        out.add(id(k.folder)); stack.append(k.folder)
        return out

    assert id(fld) not in reachable_folders(root), "the folder survived the delete"
    assert c.at_root(), "the deck was left inside the orphaned folder"
    assert c.container() is root, "container() still points at the orphan"
    # and an edit now lands somewhere that will actually be saved
    w._on_key_selected(1)
    assert w.editor._kc is None or w.editor._kc in [
        kk for pg in root.pages for kk in pg.keys.values()], \
        "the editor is still bound to an orphaned key"


def test_reordering_pages_while_deck_leaves_a_folder_does_not_crash(win, monkeypatch):
    """Confirmed audit finding: _reorder_pages captures cont before its dialog's
    nested event loop, during which the deck can navigate. Indexing cont.pages
    by controller.page_index (which then belongs to a different container) crashed
    with IndexError. Same class as _del_page."""
    from fifine_deck.model import Page, Folder
    w, cfg, c = win
    root = cfg.active_profile()
    root.pages += [Page(name="R2"), Page(name="R3"), Page(name="R4")]   # 4 root pages
    fld = Folder(name="F", pages=[Page(name="F1"), Page(name="F2")])     # 2 folder pages
    root.pages[3].key(2).action = mw.Action("open_folder", {})
    root.pages[3].key(2).folder = fld
    c.page_index = 3
    c.enter_folder(fld)          # inside the folder; reorder's cont = the folder
    c.page_index = 1
    w._reload_pages()

    class _FakeReorder:
        def __init__(self, *a, **k): pass
        def exec(self):
            c.go_back()           # deck exits folder: page_index -> 3, but folder has 2 pages
            return 1
        def order(self):
            return [1, 0]         # reverse the folder's two pages
        def deleteLater(self): pass

    monkeypatch.setattr(mw, "ReorderDialog", _FakeReorder)
    w._reorder_pages()           # must not raise IndexError
    assert [p.name for p in fld.pages] == ["F2", "F1"], "the folder was not reordered"


def test_clearing_a_password_key_deletes_its_keyring_secret(win, monkeypatch):
    """Clearing a password key must remove its keyring secrets — but only AFTER
    the config without them is saved (reap-at-save). Deleting inside _clear_key
    itself meant a failed save left the on-disk config referencing dead secrets
    (wide-audit finding); a leak on permanent save failure is the safe direction."""
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete", lambda sid: deleted.append(sid))
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)   # saves succeed
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("password", {"secret_id": "pw-xyz"})
    kc.hold_action = mw.Action("password", {"secret_id": "pw-hold"})
    w._autosave()                          # adopt: reap now owns pw-xyz/pw-hold
    w.editor.set_key(kc, 1)
    w.editor._clear_key()
    assert deleted == [], "must NOT delete before the config is saved"
    w._autosave()                          # save succeeds -> reap fires
    assert "pw-xyz" in deleted and "pw-hold" in deleted, \
        f"password secrets not reaped after a successful save: {deleted}"


def test_clear_key_keeps_secrets_while_saves_fail(win, monkeypatch):
    """The other half of the same finding: while every save FAILS, the secrets
    must survive — the on-disk config still references them."""
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete", lambda sid: deleted.append(sid))
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    kc = cfg.active_profile().pages[0].key(1)
    kc.action = mw.Action("password", {"secret_id": "pw-keep"})
    w._autosave()                          # adopted
    w.editor.set_key(kc, 1)
    w.editor._clear_key()
    def boom(*a, **k): raise OSError("disk full")
    monkeypatch.setattr(cfg, "save", boom)
    w._autosave()                          # save fails -> reap must not run
    assert deleted == [], "secrets deleted although the save failed"


def test_type_change_reaps_orphaned_secret_on_save(win, monkeypatch):
    """Changing a password key's action type away drops its secret_id from the
    config; the reap-on-save deletes that now-orphaned keyring secret, while
    keeping secrets still referenced by OTHER keys. (maximum-audit regression)"""
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete",
                        lambda sid: (deleted.append(sid), True)[1])
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)   # isolate from disk
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-1"})
    page.key(2).action = mw.Action("password", {"secret_id": "pw-2"})
    w._owned_secret_ids = set(mw.iter_config_secret_ids(cfg))   # as if just saved
    assert {"pw-1", "pw-2"} <= w._owned_secret_ids
    page.key(1).action = mw.Action("hotkey", {"keys": "ctrl+c"})   # change away
    w._autosave()
    assert deleted == ["pw-1"]                 # the orphaned one is reaped
    assert "pw-2" in w._owned_secret_ids       # the still-used one survives
    assert "pw-1" not in w._owned_secret_ids


def test_import_does_not_reap_secrets_referenced_by_the_backup(win, monkeypatch,
                                                               tmp_path):
    """Import writes a pre-import backup that still references the OLD secrets,
    so import must adopt the imported config's secrets WITHOUT deleting the old
    ones — else a restore-from-backup finds its passwords gone. (maximum-audit)"""
    import json as _json
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete", lambda sid: deleted.append(sid))
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)   # isolate from disk
    cfg.active_profile().pages[0].key(1).action = mw.Action(
        "password", {"secret_id": "pw-old"})
    w._owned_secret_ids = set(mw.iter_config_secret_ids(cfg))
    assert "pw-old" in w._owned_secret_ids
    donor = DeckConfig()                        # a different config, no pw-old
    path = tmp_path / "donor.json"
    path.write_text(_json.dumps(donor.to_dict()))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._import_config()
    assert deleted == []                        # backup still references pw-old
    assert "pw-old" not in w._owned_secret_ids  # but it is no longer "owned"


def test_failed_import_save_still_protects_pre_import_secrets(win, monkeypatch,
                                                              tmp_path):
    """Wide-audit finding: when the FINAL save of an import failed, the early
    return skipped adopting _owned_secret_ids — the in-memory config was already
    the imported one, so the NEXT successful autosave computed the pre-import
    secrets as dropped and reaped exactly what the .bak restore needs. Adoption
    must happen before the save."""
    import json as _json
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete", lambda sid: deleted.append(sid))
    w, cfg, c = win
    cfg.active_profile().pages[0].key(1).action = mw.Action(
        "password", {"secret_id": "pw-old"})
    w._owned_secret_ids = set(mw.iter_config_secret_ids(cfg))
    donor = DeckConfig()
    path = tmp_path / "donor.json"
    path.write_text(_json.dumps(donor.to_dict()))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    _AutoBox.answer = QMessageBox.StandardButton.Yes
    # backup save (has a path) succeeds; the final save (no args) fails
    real_save = cfg.save
    def picky_save(*a, **k):
        if not a and not k:
            raise OSError("disk full")
    monkeypatch.setattr(cfg, "save", picky_save)
    w._import_config()                          # final save fails, early return
    assert "pw-old" not in w._owned_secret_ids  # adopted BEFORE the save
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    w._autosave()                               # next autosave succeeds
    assert deleted == [], "pre-import secrets reaped; .bak restore is broken"


def test_quit_is_idempotent(win, monkeypatch):
    """app.py wires BOTH SIGTERM and SIGINT to _quit, and controller.stop() holds
    the non-reentrant _open_lock across its teardown. A second signal must not
    re-enter _quit -> stop() and deadlock re-acquiring that lock. (maximum-audit)"""
    from PyQt6.QtWidgets import QApplication
    w, cfg, c = win
    stops = []
    monkeypatch.setattr(c, "stop", lambda: stops.append(1))
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    monkeypatch.setattr(QApplication, "quit", lambda *a, **k: None)
    w._quit()
    w._quit()                          # second call must be a no-op
    assert stops == [1]                # controller.stop() ran exactly once


def test_import_warns_about_command_running_keys(win, monkeypatch, tmp_path):
    """Security-audit hardening: importing a config that contains keys which run
    shell commands / launch programs must say so in the confirm dialog, since an
    imported profile can hide an executable key behind an innocent label."""
    from fifine_deck.model import DeckConfig
    src = tmp_path / "hostile.json"
    other = DeckConfig()
    p = other.active_profile().pages[0]
    p.key(1).label = "Innocent"
    p.key(1).action = mw.Action("run_command", {"command": "rm -rf ~/stuff"})
    p.key(2).action = mw.Action("launch_app", {"command": "xterm"})
    other.save(str(src))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(src), "")))
    _AutoBox.answer = QMessageBox.StandardButton.No     # decline; we only check the prompt
    w, cfg, c = win
    w._import_config()
    q = _AutoBox.questions[-1]
    assert "run a shell command" in q and "2 key(s)" in q, f"no command warning: {q!r}"
    assert "rm -rf" in q, "the actual command was not shown"


def test_import_of_a_clean_config_has_no_command_warning(win, monkeypatch, tmp_path):
    from fifine_deck.model import DeckConfig
    src = tmp_path / "clean.json"
    other = DeckConfig()
    other.active_profile().pages[0].key(1).action = mw.Action("volume", {"cmd": "up"})
    other.save(str(src))
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(src), "")))
    _AutoBox.answer = QMessageBox.StandardButton.No
    w, cfg, c = win
    w._import_config()
    assert "run a shell command" not in _AutoBox.questions[-1]


def test_deck_follows_the_screen_when_enabled(win):
    """The screensaver watcher's callback sleeps the deck on blank and wakes it
    on return, gated on the config toggle."""
    w, cfg, c = win
    calls = []
    c.sleep_screen = lambda: calls.append("sleep")
    c.wake_screen = lambda: calls.append("wake")

    cfg.sleep_with_screen = True
    w._on_screen_blank(True)      # screen blanked
    w._on_screen_blank(False)     # screen returned
    assert calls == ["sleep", "wake"]

    calls.clear()
    cfg.sleep_with_screen = False  # toggled off: callback does nothing
    w._on_screen_blank(True)
    w._on_screen_blank(False)
    assert calls == []


def test_sleep_with_screen_toggle_persists_and_wakes_on_disable(win):
    w, cfg, c = win
    woke = []
    c.wake_screen = lambda: woke.append(1)
    w._set_sleep_with_screen(False)
    assert cfg.sleep_with_screen is False
    assert woke == [1], "disabling must wake the deck so it isn't stuck dark"
    w._set_sleep_with_screen(True)
    assert cfg.sleep_with_screen is True


def test_reap_retries_a_failed_keyring_delete(win, monkeypatch):
    """delete() against a locked keyring returns False; the reap must keep the
    id owned so the delete retries on the next successful save, instead of
    forgetting it forever. (wide-audit)"""
    from fifine_deck import secret_store
    deleted, fail = [], {"on": True}

    def flaky_delete(sid):
        if fail["on"]:
            return False
        deleted.append(sid)
        return True

    monkeypatch.setattr(secret_store, "delete", flaky_delete)
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-r"})
    w._autosave()                                  # adopt
    page.key(1).action = mw.Action("none", {})     # drop the reference
    w._autosave()                                  # delete FAILS (locked)
    assert deleted == [] and "pw-r" in w._owned_secret_ids, \
        "failed delete was forgotten instead of kept for retry"
    fail["on"] = False
    w._autosave()                                  # keyring unlocked: retries
    assert deleted == ["pw-r"] and "pw-r" not in w._owned_secret_ids


def test_quit_reaps_secrets_dropped_in_the_debounce_window(win, monkeypatch):
    """A secret dropped within the 600 ms debounce before Ctrl+Q was never
    reaped: the timer dies with the app and the next launch's baseline cannot
    see it. _quit must reap after its successful save. (wide-audit)"""
    from PyQt6.QtWidgets import QApplication
    from fifine_deck import secret_store
    deleted = []
    monkeypatch.setattr(secret_store, "delete",
                        lambda sid: (deleted.append(sid), True)[1])
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    monkeypatch.setattr(c, "stop", lambda: None)
    monkeypatch.setattr(QApplication, "quit", lambda *a, **k: None)
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-q"})
    w._autosave()                                  # adopt
    page.key(1).action = mw.Action("none", {})     # dropped; debounce armed
    w._quit()                                      # quit before the timer fires
    assert deleted == ["pw-q"], "secret orphaned by quitting inside the debounce"


def test_a_newline_in_a_label_does_not_break_rendering():
    """A pasted two-line label crashed render_key (Pillow refuses to measure
    multiline text), and every GUI render path was unguarded — including
    MainWindow.__init__ — so once such a label reached config.json the window
    could never open again. (round-10 audit, HIGH)"""
    from fifine_deck import rendering
    for label in ("Mute\nMic", "Hello\n\nWorld", "trailing\n", "\n", "  "):
        img = rendering.render_key(96, label)
        assert img is not None, f"render_key failed on {label!r}"


def test_label_field_rejects_pasted_newlines(win):
    """QLineEdit keeps '\\n' on paste (it only blocks typing one), so the field
    itself must refuse it — what the user sees is what the key shows."""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(1)
    w.editor.set_key(kc, 1)
    w.editor.label_edit.setText("Mute\nMic")
    assert "\n" not in w.editor.label_edit.text()


@pytest.mark.parametrize("steps", [
    "abc", 5, ["notadict"], [7, None], {"not": "a list"},
])
def test_selecting_a_key_with_malformed_steps_does_not_break_the_editor(win, steps):
    """Every other steps consumer tolerates these shapes (executor, secret
    walker, cleartext scanner), so such a config loads, runs and scans fine —
    only CLICKING the key used to raise inside the Qt slot, leaving the editor
    stuck in _building so every later edit was silently swallowed.
    (round-11 audit)"""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(3)
    kc.action = mw.Action("multi", {"steps": steps})
    w.editor.set_key(kc, 3)
    assert w.editor._building is False, "editor left in the building state"
    # and the editor still accepts edits for that key
    w.editor.label_edit.setText("edited")
    assert kc.label == "edited", "edits were silently swallowed"


def test_a_bare_form_step_survives_an_unrelated_edit(win):
    """A step may be stored as a bare action dict; the executor and both
    scanners unwrap it that way. The step editor read one level too shallow,
    so it showed "None" and the first unrelated edit (typing a label) rewrote
    the step from empty widgets, destroying the real sub-action.
    (round-11 audit)"""
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(4)
    kc.action = mw.Action("multi", {"steps": [
        {"type": "run_command", "params": {"command": "echo hello"}}]})
    w.editor.set_key(kc, 4)
    w.editor.label_edit.setText("touched")          # unrelated edit
    step = kc.action.params["steps"][0]
    inner = step.get("action", step)
    assert inner.get("type") == "run_command", f"sub-action destroyed: {step}"
    assert inner.get("params", {}).get("command") == "echo hello"


# -- copy / cut / paste / clear from the key context menu --------------------

def _two_pages(cfg, c):
    """Return (page1, page2) with page 1 shown in the grid."""
    p1 = cfg.active_profile().pages[0]
    p2 = mw.Page(name="P2")
    cfg.active_profile().pages.append(p2)
    return p1, p2


def _show_page(w, c, i):
    c.page_index = i
    c.on_page_changed()
    QApplication.processEvents()


@pytest.fixture
def keyring(monkeypatch):
    """An in-memory keyring behind secret_store, so pastes can clone secrets."""
    from fifine_deck import secret_store
    store: dict[str, str] = {}
    ids = iter(f"pw-new{n}" for n in range(100))
    monkeypatch.setattr(secret_store, "get", lambda sid: store.get(sid))
    monkeypatch.setattr(secret_store, "new_id", lambda: next(ids))

    def put(sid, value):
        store[sid] = value
        return True

    def delete(sid):
        store.pop(sid, None)
        return True

    monkeypatch.setattr(secret_store, "store", put)
    monkeypatch.setattr(secret_store, "delete", delete)
    return store


def test_copy_on_one_page_pastes_onto_another(win):
    w, cfg, c = win
    p1, p2 = _two_pages(cfg, c)
    src = p1.key(3)
    src.label, src.bg_color = "Mute", "#ff0000"
    src.action = mw.Action("hotkey", {"keys": "ctrl+m"})

    w._copy_key(3)
    _show_page(w, c, 1)
    w._paste_key(5)

    pasted = p2.keys[5]
    assert (pasted.label, pasted.bg_color, pasted.action) == \
        ("Mute", "#ff0000", mw.Action("hotkey", {"keys": "ctrl+m"}))
    assert pasted is not src
    assert p1.keys[3] is src, "copy must leave the source in place"
    assert w.selected_index == 5, "the editor should follow the pasted key"


def test_copy_is_a_snapshot_of_the_key_at_copy_time(win):
    w, cfg, c = win
    p1 = cfg.active_profile().pages[0]
    p1.key(1).label = "before"
    w._copy_key(1)
    p1.key(1).label = "after"
    w._paste_key(2)
    assert p1.keys[2].label == "before"


def test_each_paste_is_independent(win):
    w, cfg, c = win
    p1 = cfg.active_profile().pages[0]
    p1.key(1).action = mw.Action("multi", {"steps": [{"type": "none"}]})
    w._copy_key(1)
    w._paste_key(2)
    w._paste_key(3)
    p1.keys[2].action.params["steps"].append({"type": "none"})
    assert len(p1.keys[3].action.params["steps"]) == 1


def test_cut_removes_the_key_and_paste_moves_it_to_another_page(win):
    w, cfg, c = win
    p1, p2 = _two_pages(cfg, c)
    p1.key(4).label = "Move me"

    w._cut_key(4)
    assert p1.keys.get(4, mw.KeyConfig()).is_empty()
    _show_page(w, c, 1)
    w._paste_key(1)
    assert p2.keys[1].label == "Move me"


def test_copying_or_cutting_an_empty_key_keeps_the_clipboard(win):
    w, cfg, c = win
    cfg.active_profile().pages[0].key(1).label = "kept"
    w._copy_key(1)
    w._copy_key(9)
    w._cut_key(9)
    w._paste_key(2)
    assert cfg.active_profile().pages[0].keys[2].label == "kept"


def test_pasting_over_a_folder_with_content_asks_first(win):
    w, cfg, c = win
    page = cfg.active_profile().pages[0]
    page.key(1).label = "new"
    target = page.key(2)
    target.action = mw.Action("open_folder", {})
    w._ensure_folder(target)
    target.folder.pages[0].key(1).label = "inside"

    w._copy_key(1)
    _AutoBox.answer = QMessageBox.StandardButton.No
    w._paste_key(2)
    assert len(_AutoBox.questions) == 1
    assert page.keys[2] is target, "declining must keep the folder"

    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._paste_key(2)
    assert page.keys[2].label == "new" and page.keys[2].folder is None


def test_pasted_password_key_gets_its_own_secret(win, keyring):
    """Sharing the secret_id would make the paste's password editor rewrite
    the original's keyring entry."""
    w, cfg, c = win
    keyring["pw-orig"] = "s3cret"
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-orig"})

    w._copy_key(1)
    w._paste_key(2)

    new_sid = page.keys[2].action.params["secret_id"]
    assert new_sid != "pw-orig"
    assert keyring[new_sid] == "s3cret"
    assert _AutoBox.warns == []


def test_paste_shares_the_secret_and_warns_when_the_keyring_refuses(win, keyring,
                                                                   monkeypatch):
    from fifine_deck import secret_store
    w, cfg, c = win
    keyring["pw-orig"] = "s3cret"
    monkeypatch.setattr(secret_store, "store", lambda sid, v: False)
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-orig"})

    w._copy_key(1)
    w._paste_key(2)

    assert page.keys[2].action.params["secret_id"] == "pw-orig", \
        "dropping the id would silently break the pasted key"
    assert len(_AutoBox.warns) == 1


def test_a_cut_password_key_keeps_its_secret_until_it_is_pasted(win, keyring,
                                                                 monkeypatch):
    """The cut key is gone from the config, so the reap would delete its
    secret on the next save and the paste would have nothing to clone."""
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    keyring["pw-orig"] = "s3cret"
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-orig"})
    w._autosave()                          # the reap now owns pw-orig

    w._cut_key(1)
    w._autosave()
    assert keyring.get("pw-orig") == "s3cret"

    w._paste_key(2)
    assert keyring[page.keys[2].action.params["secret_id"]] == "s3cret"

    page.key(3).label = "something else"
    w._copy_key(3)                         # the cut key leaves the clipboard
    w._autosave()
    assert "pw-orig" not in keyring, "the unpinned secret should be reaped"


def test_clearing_a_paste_before_any_save_still_reaps_its_secret(win, keyring,
                                                                  monkeypatch):
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    keyring["pw-orig"] = "s3cret"
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-orig"})
    w._autosave()

    w._copy_key(1)
    w._paste_key(2)
    new_sid = page.keys[2].action.params["secret_id"]
    w._clear_key(2)
    w._autosave()
    assert new_sid not in keyring
    assert keyring["pw-orig"] == "s3cret", "still on the clipboard and key 1"


def test_quit_reaps_secrets_held_only_by_the_clipboard(win, keyring, monkeypatch):
    w, cfg, c = win
    monkeypatch.setattr(cfg, "save", lambda *a, **k: None)
    monkeypatch.setattr(c, "stop", lambda: None)
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: None))
    keyring["pw-orig"] = "s3cret"
    page = cfg.active_profile().pages[0]
    page.key(1).action = mw.Action("password", {"secret_id": "pw-orig"})
    w._autosave()

    w._cut_key(1)
    w._quit()
    assert "pw-orig" not in keyring


def _menu_items(menu):
    return {a.text(): a for a in menu.actions() if not a.isSeparator()}


def test_menu_enables_only_what_applies(win):
    w, cfg, c = win
    items = _menu_items(w._build_key_menu(1))
    assert [k for k, a in items.items() if a.isEnabled()] == []

    cfg.active_profile().pages[0].key(1).label = "x"
    w._copy_key(1)
    items = _menu_items(w._build_key_menu(1))
    assert all(a.isEnabled() for a in items.values())
    items = _menu_items(w._build_key_menu(2))
    assert [k for k, a in items.items() if a.isEnabled()] == ["Paste"]


def test_menu_clear_key_does_what_the_clear_button_does(win, monkeypatch):
    w, cfg, c = win
    kc = cfg.active_profile().pages[0].key(3)
    kc.label = "gone"
    kc.action = mw.Action("open_folder", {})
    w._ensure_folder(kc)
    kc.folder.pages[0].key(1).label = "inside"
    monkeypatch.setattr(mw.QMenu, "exec",
                        lambda self, pos: _menu_items(self)["Clear key"])

    _AutoBox.answer = QMessageBox.StandardButton.Yes
    w._on_key_menu(3, None)

    assert len(_AutoBox.questions) == 1, "the folder confirmation must still run"
    assert kc.is_empty()


def test_menu_choice_is_dropped_if_the_page_changed_while_open(win, monkeypatch):
    w, cfg, c = win
    p1, p2 = _two_pages(cfg, c)
    p1.key(1).label = "copied"
    w._copy_key(1)
    p2.key(2).label = "keep me"

    def exec_and_switch(self, pos):
        _show_page(w, c, 1)
        return _menu_items(self)["Paste"]

    monkeypatch.setattr(mw.QMenu, "exec", exec_and_switch)
    w._on_key_menu(2, None)
    assert p2.keys[2].label == "keep me"


def test_shortcut_acts_on_the_selected_key_only(win):
    w, cfg, c = win
    cfg.active_profile().pages[0].key(1).label = "x"
    w._on_key_shortcut(w._copy_key)
    assert w._key_clipboard is None, "no selection: nothing to copy"
    w._on_key_selected(1)
    w._on_key_shortcut(w._copy_key)
    assert w._key_clipboard.label == "x"
