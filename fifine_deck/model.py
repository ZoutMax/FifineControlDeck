"""
Configuration model for fifine Control Deck (Linux).

A deck has one or more Profiles. Each Profile has one or more Pages. Each Page
maps key indices (1..KEY_COUNT) to KeyConfig entries, and knob indices to
KnobConfig entries. Everything serializes to / from JSON so the GUI and the
runtime daemon share one source of truth.

Config lives at:  ~/.config/fifine-control-deck/config.json
User icons at:    ~/.config/fifine-control-deck/icons/
"""
from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)

CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "fifine-control-deck")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
ICONS_DIR = os.path.join(CONFIG_DIR, "icons")
CONFIG_VERSION = 1


def ensure_dirs() -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    os.makedirs(ICONS_DIR, exist_ok=True)


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


def _as_dict(v) -> dict:
    """Defensive: hand-edited configs can hold any JSON type anywhere."""
    return v if isinstance(v, dict) else {}


def _pages_shape_ok(pages, _depth: int = 0) -> bool:
    """True if every page is a mapping whose keys/knobs are mappings, and every
    nested folder holds a list of such pages.

    Both structural gates stopped at profile -> pages, so a page whose "keys"
    was a list, or a folder whose "pages" was a string, passed the gate and
    then raised deeper inside from_dict — where nothing moves the file to
    .corrupt, so the app simply failed to start on every launch. The depth cap
    matches the step walker and stops a hand-built cycle.
    """
    if _depth > 32 or not isinstance(pages, list):
        return False
    for pg in pages:
        if not isinstance(pg, dict):
            return False
        for field in ("keys", "knobs"):
            if field in pg and not isinstance(pg[field], dict):
                return False
        for kc in (pg.get("keys") or {}).values():
            if not isinstance(kc, dict):
                return False
            folder = kc.get("folder")
            if folder is not None:
                if not isinstance(folder, dict):
                    return False
                if "pages" in folder and not _pages_shape_ok(
                        folder["pages"], _depth + 1):
                    return False
    return True


def _as_str(v, default: str) -> str:
    """Coerce a scalar that must be a string. A null/number here would pass
    load() structurally and then crash the GUI at startup on every launch —
    a loop the corrupt-config recovery can't catch because json.load and
    from_dict both succeed."""
    return v if isinstance(v, str) else default


@dataclass
class Action:
    """A single action bound to a key or knob gesture.

    type is one of the keys in actions.ACTION_TYPES; params is type-specific.
    """
    type: str = "none"
    params: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"type": self.type, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Action":
        d = _as_dict(d)
        if not d:
            return cls()
        return cls(type=_as_str(d.get("type"), "none"),
                   params=dict(_as_dict(d.get("params"))))


@dataclass
class KeyConfig:
    """Appearance + behaviour of one key on one page."""
    label: str = ""
    icon: str = ""              # absolute path to an image, or "" for generated tile
    bg_color: str = "#101020"
    text_color: str = "#ffffff"
    action: Action = field(default_factory=Action)
    # Optional long-press action (fires after HOLD_THRESHOLD while the key is
    # held; the primary action then fires only on a short press's release).
    # type "none" == no hold action, and is omitted from the saved config.
    hold_action: Action = field(default_factory=Action)
    folder: "Folder | None" = None   # set when action == "open_folder"

    def to_dict(self) -> dict:
        d = {
            "label": self.label,
            "icon": self.icon,
            "bg_color": self.bg_color,
            "text_color": self.text_color,
            "action": self.action.to_dict(),
        }
        if self.hold_action.type != "none":
            d["hold_action"] = self.hold_action.to_dict()
        if self.folder is not None:
            d["folder"] = self.folder.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "KeyConfig":
        d = _as_dict(d)
        fdata = d.get("folder")
        return cls(
            label=_as_str(d.get("label"), ""),
            icon=_as_str(d.get("icon"), ""),
            bg_color=_as_str(d.get("bg_color"), "#101020"),
            text_color=_as_str(d.get("text_color"), "#ffffff"),
            action=Action.from_dict(d.get("action")),
            hold_action=Action.from_dict(d.get("hold_action")),
            folder=Folder.from_dict(fdata) if isinstance(fdata, dict) else None,
        )

    def is_empty(self) -> bool:
        return (not self.label and not self.icon
                and self.action.type == "none"
                and self.hold_action.type == "none"
                and self.folder is None)


@dataclass
class KnobConfig:
    """Behaviour of one knob/dial: press, rotate left, rotate right."""
    label: str = ""
    press: Action = field(default_factory=Action)
    left: Action = field(default_factory=Action)
    right: Action = field(default_factory=Action)

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "press": self.press.to_dict(),
            "left": self.left.to_dict(),
            "right": self.right.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "KnobConfig":
        d = _as_dict(d)
        return cls(
            label=_as_str(d.get("label"), ""),
            press=Action.from_dict(d.get("press")),
            left=Action.from_dict(d.get("left")),
            right=Action.from_dict(d.get("right")),
        )


@dataclass
class Page:
    """A page of key/knob bindings. keys maps a 1-based key index -> KeyConfig."""
    name: str = "Page"
    id: str = field(default_factory=_new_id)
    keys: dict[int, KeyConfig] = field(default_factory=dict)
    knobs: dict[int, KnobConfig] = field(default_factory=dict)

    def key(self, index: int) -> KeyConfig:
        if index not in self.keys:
            self.keys[index] = KeyConfig()
        return self.keys[index]

    def knob(self, index: int) -> KnobConfig:
        if index not in self.knobs:
            self.knobs[index] = KnobConfig()
        return self.knobs[index]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "id": self.id,
            "keys": {str(k): v.to_dict() for k, v in self.keys.items()},
            "knobs": {str(k): v.to_dict() for k, v in self.knobs.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Page":
        d = _as_dict(d)
        keys: dict[int, KeyConfig] = {}
        for k, v in _as_dict(d.get("keys")).items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue        # malformed index: drop the entry, keep the page
            if idx in keys:
                # int() maps "1", "01" and " 1" to the same slot, so a
                # hand-edited page could hold two entries for one key and the
                # last one iterated silently won. Say which one was dropped
                # rather than letting a key quietly change behaviour.
                log.warning("page %r: key %r duplicates key %s; keeping the "
                            "first and ignoring this one", d.get("name"), k, idx)
                continue
            keys[idx] = KeyConfig.from_dict(v)
        knobs: dict[int, KnobConfig] = {}
        for k, v in _as_dict(d.get("knobs")).items():
            try:
                knobs[int(k)] = KnobConfig.from_dict(v)
            except (TypeError, ValueError):
                continue
        return cls(
            name=_as_str(d.get("name"), "Page"),
            id=_as_str(d.get("id"), "") or _new_id(),
            keys=keys,
            knobs=knobs,
        )


@dataclass
class Folder:
    """A nested key-set owned by a key (like a Stream Deck folder). Has its own
    pages; enter it from a key, and a 'Back' key returns to the parent."""
    name: str = "Folder"
    id: str = field(default_factory=_new_id)
    pages: list[Page] = field(default_factory=lambda: [Page(name="Main")])

    def to_dict(self) -> dict:
        return {"name": self.name, "id": self.id,
                "pages": [p.to_dict() for p in self.pages]}

    @classmethod
    def from_dict(cls, d: dict) -> "Folder":
        d = _as_dict(d)
        raw = d.get("pages")
        pages = ([Page.from_dict(p) for p in raw] if isinstance(raw, list) else []) \
            or [Page(name="Main")]
        return cls(name=_as_str(d.get("name"), "Folder"),
                   id=_as_str(d.get("id"), "") or _new_id(), pages=pages)


@dataclass
class Profile:
    """A named collection of pages. Optionally auto-activated for an app (wm_class)."""
    name: str = "Default"
    id: str = field(default_factory=_new_id)
    pages: list[Page] = field(default_factory=lambda: [Page(name="Main")])
    wm_class: str = ""          # optional: focus-follow auto-switch (future)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "id": self.id,
            "wm_class": self.wm_class,
            "pages": [p.to_dict() for p in self.pages],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Profile":
        d = _as_dict(d)
        raw = d.get("pages")
        pages = ([Page.from_dict(p) for p in raw] if isinstance(raw, list) else []) \
            or [Page(name="Main")]
        return cls(
            name=_as_str(d.get("name"), "Default"),
            id=_as_str(d.get("id"), "") or _new_id(),
            wm_class=_as_str(d.get("wm_class"), ""),
            pages=pages,
        )


@dataclass
class DeckConfig:
    """Top-level persisted configuration."""
    version: int = CONFIG_VERSION
    brightness: int = 80
    glow: bool = True          # glow a key on the device while it is pressed
    snap_hint_dismissed: bool = False   # user ticked "don't show again" on the snap USB hint
    sleep_with_screen: bool = True   # blank the deck when the screen/monitor blanks
    profiles: list[Profile] = field(default_factory=lambda: [Profile()])
    active_profile_id: str = ""

    def __post_init__(self):
        if not self.active_profile_id and self.profiles:
            self.active_profile_id = self.profiles[0].id

    # -- lookups -----------------------------------------------------------
    def active_profile(self) -> Profile:
        for p in self.profiles:
            if p.id == self.active_profile_id:
                return p
        return self.profiles[0]

    def profile_by_id(self, pid: str) -> Optional[Profile]:
        return next((p for p in self.profiles if p.id == pid), None)

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "brightness": self.brightness,
            "glow": self.glow,
            "snap_hint_dismissed": self.snap_hint_dismissed,
            "sleep_with_screen": self.sleep_with_screen,
            "active_profile_id": self.active_profile_id,
            "profiles": [p.to_dict() for p in self.profiles],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DeckConfig":
        d = _as_dict(d)
        raw = d.get("profiles")
        profiles = ([Profile.from_dict(p) for p in raw] if isinstance(raw, list)
                    else []) or [Profile()]
        try:
            brightness = max(0, min(100, int(d.get("brightness", 80))))
        except (TypeError, ValueError, OverflowError):
            # OverflowError: json.loads accepts Infinity / -Infinity / 1e999 by
            # default and parses them to float('inf'), and int(inf) raises
            # OverflowError (an ArithmeticError, so the old TypeError/ValueError
            # guard missed it). A hand-edited or synced config with inf here
            # otherwise crashed startup UNRECOVERABLY — the outer recovery did
            # not catch it either, so it was a re-crash-every-launch loop. NaN
            # was always fine (int(nan) raises ValueError).
            brightness = 80
        try:
            # Coerce to a real int: passing it through verbatim let a JSON inf
            # version become float('inf') on the object, which round-trips back
            # out as "version": Infinity on the next save. load() re-derives the
            # newer-version decision from the raw data separately.
            version = int(d.get("version", CONFIG_VERSION))
        except (TypeError, ValueError, OverflowError):
            version = CONFIG_VERSION
        cfg = cls(
            version=version,
            brightness=brightness,
            glow=bool(d.get("glow", True)),
            snap_hint_dismissed=bool(d.get("snap_hint_dismissed", False)),
            sleep_with_screen=bool(d.get("sleep_with_screen", True)),
            profiles=profiles,
            active_profile_id=_as_str(d.get("active_profile_id"), ""),
        )
        return cfg

    def save(self, path: Optional[str] = None) -> None:
        # Resolved here, not as a default argument: a default binds CONFIG_PATH
        # at import, so redirecting it later (as the tests do) would silently
        # miss every save() call that relies on the default.
        path = path or CONFIG_PATH
        ensure_dirs()
        tmp = path + ".tmp"
        # The config can hold secrets (a password action falls back to storing
        # the value here when no keyring is available), so create the file
        # private from the start. Writing it 0644 and chmod'ing afterwards
        # leaves a window in which any local user can read it.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            # O_CREAT's mode applies only when the file is CREATED. A stale
            # .tmp left 0644 by an older version's crash would keep its mode
            # and os.replace would carry that onto config.json — so force it.
            try:
                os.fchmod(fd, 0o600)
            except BaseException:
                os.close(fd)      # fdopen never ran, so nothing else will
                raise
            with os.fdopen(fd, "w") as f:
                json.dump(self.to_dict(), f, indent=2)
                # fsync before the rename: without it, a power loss inside the
                # writeback window can journal the rename before the data
                # blocks land, leaving a zero-length config.json after reboot
                # (XFS/btrfs; ext4's auto_da_alloc only mitigates by chance).
                f.flush()
                os.fsync(fd)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        # os.replace carries the temp file's 0600 mode onto the real path.
        # Inside the cleanup guard too: a failed rename (a read-only directory,
        # path turned into a directory) otherwise left the .tmp behind — a
        # private half-shadow copy of the config that the user never learns
        # about and nothing ever removes.
        try:
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        # Persist the rename itself. Best-effort: some filesystems refuse
        # directory fsync, and losing the rename (not the data) on power cut
        # just means the previous config shows up — never a truncated one.
        try:
            dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    @staticmethod
    def looks_like_config(data) -> bool:
        """Structural sanity check for imported data (avoid wiping the live
        config when the user picks an unrelated JSON file)."""
        if not isinstance(data, dict):
            return False
        profiles = data.get("profiles")
        if not isinstance(profiles, list) or not profiles:
            return False
        for p in profiles:
            if not isinstance(p, dict) or not isinstance(p.get("pages"), list):
                return False
            if not _pages_shape_ok(p["pages"]):
                return False
        return True

    @staticmethod
    def is_loadable_shape(data) -> bool:
        """Structural check for OUR OWN config on load. Deliberately weaker than
        looks_like_config: that one backs the import dialog, where an empty
        profile list means the user picked a useless file and should be told.

        Here an empty list is legitimate — from_dict's `or [Profile()]` fallback
        has always turned it into a working default while KEEPING the user's
        brightness, glow and other top-level settings. Rejecting it would move a
        perfectly loadable config to .corrupt and reset those settings.

        The `profiles` KEY must still be present: its absence is what
        distinguishes a mistyped top-level key ("Profiles") or some other
        application's JSON from a real config, which is the whole point of
        gating load() on a shape check.

        EVERY profile must be well-formed, and that strictness is the point.

        0.12.0 loosened this to "any profile looks like one", reasoning that one
        hand-edited profile should not send the whole file to .corrupt when
        from_dict is total and would keep the rest. That reasoning was WRONG,
        and the trade it made was strictly bad.

        from_dict is total only in the sense that it does not raise. For a
        profile whose `pages` is a JSON object instead of a list — a jq mishap,
        a merge conflict, a sync — it keeps the name and id and SUBSTITUTES A
        SINGLE EMPTY PAGE, silently discarding every key that object held. The
        loosened gate let such a file load, and the first save (which _quit
        performs unconditionally) then wrote the mangled result over the
        original with no backup of any kind. A differential fuzz over 400
        generated configs found 25 where 0.11.3 preserved a recoverable copy
        and 0.12.0 did not.

        Failing the gate is not data loss: the file is moved to .corrupt intact
        and the user is told. Losing a profile's contents with no copy anywhere
        is. Prefer the recoverable annoyance every time.
        """
        if not isinstance(data, dict) or "profiles" not in data:
            return False
        profiles = data["profiles"]
        if not isinstance(profiles, list):
            return False
        for p in profiles:
            if not isinstance(p, dict) or not isinstance(p.get("pages"), list):
                return False
            if not _pages_shape_ok(p["pages"]):
                return False
        return True

    @classmethod
    def load(cls, path: Optional[str] = None) -> "DeckConfig":
        path = path or CONFIG_PATH          # resolved at call time; see save()
        if not os.path.exists(path):
            cfg = cls()
            cfg.save(path)
            return cfg
        # Read and parse in SEPARATE guards. An OSError from the read (EIO on a
        # flaky/removable/network mount, EMFILE under fd exhaustion, ENOMEM)
        # means the file may be perfectly valid — treating that as corruption
        # would move the good config aside and replace it with a fresh default,
        # silently wiping the user's real configuration. So IO errors propagate;
        # only a genuine decode/shape problem triggers the destructive recovery.
        # Read BYTES and decode inside the try: text mode would decode here,
        # outside it, and a non-UTF-8 byte (a label typed in a Latin-1 editor,
        # a mangled sync, a torn write) raises UnicodeDecodeError — a
        # ValueError, not an OSError — which escaped both this guard and every
        # caller's `except OSError`. The GUI then died before any window
        # appeared and headless restart-stormed, forever, with nothing on disk
        # changed to break the loop. A broken *syntax* was recovered while
        # broken *bytes* were a permanent brick.
        with open(path, "rb") as f:
            raw_bytes = f.read()
        try:
            raw = raw_bytes.decode("utf-8")
            data = json.loads(raw)
            # from_dict is TOTAL: _as_dict/_as_str coerce anything parseable,
            # so it cannot raise on a wrong-SHAPED config — only a JSON syntax
            # error ever reached the recovery below, never the "wrong shape"
            # case its own comment claims to cover. So a mistyped top-level key
            # ("Profiles"), a top-level list, or some other app's JSON loaded as
            # a fresh empty profile, left the real config in place unbacked, and
            # the first autosave 600 ms later overwrote the user's only copy.
            # Gate on the structural check so those take the preserve-and-restart
            # path instead.
            if not cls.is_loadable_shape(data):
                raise ValueError("not a deck config")
            # A config written by a NEWER build: from_dict keeps only the keys
            # this build knows, and save() then writes the stripped result back
            # under the newer version number — so every setting the new build
            # added is destroyed, and the new build cannot even tell it was
            # downgraded. Keep one copy per version before that can happen. The
            # common way in is syncing config.json between two machines on
            # different versions.
            try:
                found = int(data.get("version", CONFIG_VERSION))
            except (TypeError, ValueError, OverflowError):
                found = CONFIG_VERSION      # OverflowError: a JSON inf version
            if found > CONFIG_VERSION:
                # _next_backup_path, not "skip if it exists": a SECOND, different
                # newer config synced in later was stripped with no backup at
                # all, because the slot was already taken by the first one.
                keep = _next_backup_path(f"{path}.v{found}")
                try:
                    shutil.copy2(path, keep)
                    log.warning("config.json was written by a newer version "
                                "(v%s > v%s); settings this build does not "
                                "know will be dropped. Kept a copy at %s",
                                found, CONFIG_VERSION, keep)
                except OSError:
                    log.warning("config.json is from a newer version (v%s); "
                                "could not back it up", found)
            cfg = cls.from_dict(data)
            if found > CONFIG_VERSION:
                # Label the file for what it now IS. from_dict passed `version`
                # through verbatim, so the next save wrote a stripped config
                # still claiming to be v%s — and the newer build reading it back
                # would trust its own fields as merely absent rather than
                # destroyed. The full copy is at `keep` either way.
                cfg.version = CONFIG_VERSION
            return cfg
        except (json.JSONDecodeError, AttributeError, ValueError,
                TypeError, KeyError, RecursionError, ArithmeticError):
            # ArithmeticError (OverflowError) is defense in depth for the same
            # class as the brightness/version guards above: any int()/float()
            # over a JSON inf ANYWHERE in from_dict now takes the preserve-and-
            # restart path instead of crashing startup in an unrecoverable loop.
            # RecursionError is a RuntimeError, so it used to sail past this
            # list and out of load() as an unhandled crash at startup. Folders
            # nest arbitrarily and from_dict recurses per level, so a config
            # with a few hundred levels — hand-written, or synced from a build
            # with a deeper limit — has to take the preserve-and-restart path
            # like any other unreadable file.
            # Corrupt or structurally-invalid config (bad JSON *or* wrong shape):
            # preserve it and start fresh rather than crash on launch. NOT
            # ".bak" — that's the import flow's backup of a known-GOOD config
            # (main_window._import_config), and overwriting it with this
            # corpse would destroy the one copy the user could restore from.
            #
            # _next_backup_path, not a fixed ".corrupt": the second corruption
            # event would otherwise overwrite the first, and by then the file
            # being saved is the near-empty config this recovery just created,
            # while the copy it replaces held the user's real work.
            corpse = _next_backup_path(path + ".corrupt")
            try:
                os.replace(path, corpse)
            except OSError:
                log.warning("config at %s could not be read and could not be "
                            "moved aside either; starting from defaults", path)
            else:
                # SAY it. This renames the user's configuration and hands them a
                # blank one — from their side every profile, page and key just
                # vanished. Doing that silently is indistinguishable from the
                # data-loss bug this recovery exists to prevent, and leaves them
                # no idea their old settings are sitting right next to it.
                log.warning("config at %s could not be read; it has been kept as "
                            "%s and replaced with defaults", path, corpse)
            cfg = cls()
            cfg.save(path)
            return cfg


def _next_backup_path(base: str, limit: int = 20) -> str:
    """A backup path that does not already exist: `base`, else `base.2`, `.3`…

    A fixed backup name loses the thing it was protecting on the second use.
    Try a friend's config, dislike it, import a different one, and import #2's
    backup overwrites import #1's — which held the only copy of the
    configuration you actually built. The corrupt-config path already reasons
    about not clobbering this file; it just clobbered its own.

    Past `limit` it reuses the last slot rather than growing without bound: at
    that point the early backups are the valuable ones.
    """
    if not os.path.exists(base):
        return base
    for n in range(2, limit + 1):
        candidate = f"{base}.{n}"
        if not os.path.exists(candidate):
            return candidate
    return f"{base}.{limit}"


def _is_users_work(kc) -> bool:
    """True if this key is something the user made, rather than scaffolding.

    Every folder page is created with a Back key, so counting it would tell a
    user their empty folder holds one key and inflate every nested total by the
    number of pages.
    """
    return not kc.is_empty() and kc.action.type != "folder_back"


def _folder_loss_summary(folder) -> str:
    """How much is inside a folder, counted through every nested level.

    Used by the confirmations for destructive edits: what a folder holds is
    invisible from the key that owns it, so "this deletes a folder" is not
    enough information to answer with.
    """
    keys = pages = 0
    stack = [folder]
    while stack:
        f = stack.pop()
        for page in getattr(f, "pages", []):
            pages += 1
            for kc in page.keys.values():
                if _is_users_work(kc):
                    keys += 1
                if kc.folder is not None:
                    stack.append(kc.folder)
    bits = []
    if keys:
        bits.append(f"{keys} key{'s' if keys != 1 else ''}")
    if pages > 1:
        bits.append(f"{pages} pages")
    return " across ".join(bits)


def _page_loss_summary(page) -> str:
    """What deleting `page` would destroy, or "" if the page is untouched."""
    keys = [kc for kc in page.keys.values() if _is_users_work(kc)]
    folders = [kc for kc in keys if kc.folder is not None]
    if not keys:
        return ""
    bits = [f"{len(keys)} configured key{'s' if len(keys) != 1 else ''}"]
    for kc in folders:
        inner = _folder_loss_summary(kc.folder)
        name = kc.label or "a folder"
        bits.append(f"the folder '{name}'"
                    + (f" ({inner})" if inner else " (empty)"))
    return ", including ".join([bits[0], "; ".join(bits[1:])]) if folders else bits[0]


def _iter_step_action_dicts(params, _depth=0):
    """Yield the action-dict of every nested step, recursing into nested
    multi-steps, tolerant of malformed or hostile shapes (never raises).

    Steps live as raw dicts inside a parent action's params: Action.from_dict
    keeps params a shallow dict and never turns steps into Action objects, so
    an imported config carries whatever shape it was given. A step's sub-action
    may itself be a "multi" whose own steps run at execute() time (actions.py's
    execute() recurses), so we recurse here too, or the import warning would
    miss a command hidden one level down. The depth cap stops a hand-built
    cyclic or pathologically deep config from overflowing the stack.
    """
    if _depth > 32 or not isinstance(params, dict):
        return
    steps = params.get("steps")
    if not isinstance(steps, (list, tuple)):
        return
    for step in steps:
        if not isinstance(step, dict):
            continue
        inner = step.get("action", step)
        if not isinstance(inner, dict):
            continue
        yield inner
        yield from _iter_step_action_dicts(inner.get("params"), _depth + 1)


def _action_secret_ids(a):
    """Yield every keyring secret_id one action owns — directly (a "type
    password" action) and through any multi-step sub-actions."""
    if a is None:
        return
    params = getattr(a, "params", None)
    # Only STRING ids: params values are copied verbatim from JSON (unlike
    # every other field, which goes through _as_str), so a list or object here
    # reached set() in MainWindow.__init__ and raised "unhashable type" out of
    # the window constructor — an unrecoverable startup loop, since the config
    # is structurally valid and load()'s corrupt recovery never fires.
    if getattr(a, "type", None) == "password" and isinstance(params, dict):
        sid = params.get("secret_id")
        if sid and isinstance(sid, str):
            yield sid
    for inner in _iter_step_action_dicts(params):
        if inner.get("type") == "password":
            p = inner.get("params")
            sid = p.get("secret_id") if isinstance(p, dict) else None
            if sid and isinstance(sid, str):
                yield sid


def _iter_pages_secret_ids(pages):
    """Yield every secret_id on the given pages' keys AND knobs, recursing into
    any folders. Knobs and folder knobs count: a knob press/left/right can be a
    "type password" action too, so a reconcile that skipped them would delete a
    secret still in use."""
    seen = set()
    stack = list(pages)
    while stack:
        page = stack.pop()
        if page is None:
            continue
        for kc in getattr(page, "keys", {}).values():
            yield from _action_secret_ids(getattr(kc, "action", None))
            yield from _action_secret_ids(getattr(kc, "hold_action", None))
            folder = getattr(kc, "folder", None)
            if folder is not None and id(folder) not in seen:
                seen.add(id(folder))
                stack.extend(getattr(folder, "pages", []))
        for kn in getattr(page, "knobs", {}).values():
            for slot in ("press", "left", "right"):
                yield from _action_secret_ids(getattr(kn, slot, None))


def iter_key_secret_ids(kc):
    """Yield every keyring secret_id a key owns — through its action, hold
    action, any multi-step sub-actions, and any nested folder (recursively,
    including that folder's knobs).

    A "type password" action stores only a secret_id in the config; the secret
    itself lives in the OS keyring. Removing the key must delete that secret or
    it orphans in the keyring forever. Used by the GUI's Clear-key path.
    """
    if kc is None:
        return
    yield from _action_secret_ids(getattr(kc, "action", None))
    yield from _action_secret_ids(getattr(kc, "hold_action", None))
    folder = getattr(kc, "folder", None)
    if folder is not None:
        yield from _iter_pages_secret_ids(getattr(folder, "pages", []))


def _iter_key_actions(kc):
    """Yield every Action a key owns: its action, hold action, and every key
    and knob action inside its folder, through any depth of nesting."""
    stack = [kc]
    while stack:
        k = stack.pop()
        yield k.action
        yield k.hold_action
        if k.folder is None:
            continue
        for page in k.folder.pages:
            stack.extend(page.keys.values())
            for kn in page.knobs.values():
                yield kn.press
                yield kn.left
                yield kn.right


def clone_key(kc, remap_secret=None):
    """An independent copy of `kc`, for pasting it somewhere else.

    Deep, because Action.params holds multi-step lists that a shallow copy
    would share between the original and the paste. Every nested folder and
    page gets a fresh id: page ids tag monitor frames and drag payloads, so
    two pages sharing one would accept each other's.

    `remap_secret(old_id) -> new_id` is applied to every keyring secret_id the
    copy references. Without it, editing the pasted key's password would
    rewrite the original key's secret too, since both would store under the
    same id.
    """
    dup = copy.deepcopy(kc)
    stack = [dup]
    while stack:
        k = stack.pop()
        if k.folder is None:
            continue
        k.folder.id = _new_id()
        for page in k.folder.pages:
            page.id = _new_id()
            stack.extend(page.keys.values())
    if remap_secret is None:
        return dup
    for a in _iter_key_actions(dup):
        targets = [a.params] if a.type == "password" else []
        targets += [inner.get("params") for inner in _iter_step_action_dicts(a.params)
                    if inner.get("type") == "password"]
        for params in targets:
            if isinstance(params, dict) and isinstance(params.get("secret_id"), str) \
                    and params["secret_id"]:
                params["secret_id"] = remap_secret(params["secret_id"])
    return dup


def iter_config_secret_ids(config):
    """Yield every keyring secret_id referenced ANYWHERE in the config — every
    key and knob action (with their hold/multi-step sub-actions) on every page
    of every profile, recursing into folders.

    Used to reap a secret the config no longer references (e.g. after a password
    key's action type is changed away). MUST be exhaustive: a missed reference
    would delete a secret still in use, which is worse than the leak it fixes.
    """
    pages = []
    for prof in getattr(config, "profiles", []):
        pages.extend(getattr(prof, "pages", []))
    yield from _iter_pages_secret_ids(pages)


def iter_command_actions(config):
    """Yield (where, command) for every action in a config that RUNS A SHELL
    COMMAND or LAUNCHES A PROGRAM (run_command / launch_app) on a keypress,
    through hold actions, multi-step sub-actions, nested folders, and knobs.

    Used to warn on IMPORT: a config from someone else (a forum, a sync) can
    hide an executable key behind an innocent label and icon, and it fires the
    moment the key is pressed. Importing arbitrary executable content is a
    documented capability, so this is a heads-up, not a block.
    """
    EXEC = {"run_command", "launch_app"}

    def _cmd(params):
        return params.get("command", "") if isinstance(params, dict) else ""

    def from_action(a, where):
        if a is None:
            return
        params = getattr(a, "params", None)
        if getattr(a, "type", None) in EXEC:
            yield (where, _cmd(params))
        for inner in _iter_step_action_dicts(params):
            if inner.get("type") in EXEC:
                yield (where + " (multi-step)", _cmd(inner.get("params")))

    def walk(cont, prefix):
        for page in getattr(cont, "pages", []):
            for idx, kc in page.keys.items():
                w = prefix + " key " + str(idx) + (" '" + kc.label + "'" if kc.label else "")
                yield from from_action(kc.action, w)
                yield from from_action(kc.hold_action, w + " (hold)")
                if kc.folder is not None:
                    yield from walk(kc.folder, w + " >")
            for idx, kn in page.knobs.items():
                for slot in ("press", "left", "right"):
                    yield from from_action(getattr(kn, slot, None),
                                           prefix + " knob " + str(idx) + " " + slot)

    for prof in getattr(config, "profiles", []):
        yield from walk(prof, prof.name)
