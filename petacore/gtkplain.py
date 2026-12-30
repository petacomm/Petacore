"""Text in the GNOME build is shown exactly as it is written.

Several Adwaita widgets read their text as Pango markup: a row's title and
subtitle, a group's title and description, a status page's description, a
toast. Markup gives "&" and "<" a meaning, so a plan called "Fix & ship", a
signing key "Name <mail@example.com>" or a translation such as "Build &
Export" did not show at all — Pango refused the whole string and the label
stayed empty, with only a warning on the terminal.

Petacore never puts markup in these widgets on purpose, so the fix is made
once, here, for every widget at once rather than at each of the hundreds of
places that set a text: rows are told their text is plain, and the few
widgets that have no such switch get their text escaped on the way in.
Imported by the window, before anything is built.
"""
import gi

gi.require_version("Adw", "1")
from gi.repository import Adw, GLib  # noqa: E402

_done = False


def _escape(value):
    return GLib.markup_escape_text(value) if isinstance(value, str) else value


def _plain_by_default(cls):
    """A widget with a use-markup switch starts with it off."""
    original = cls.__init__

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("use_markup", False)
        # The texts are set after the switch: GObject applies construction
        # properties in no fixed order, and a title parsed before the switch
        # is off still warns about markup it was never meant to have.
        later = {k: kwargs.pop(k) for k in ("title", "subtitle")
                 if k in kwargs}
        original(self, *args, **kwargs)
        for key, value in later.items():
            self.set_property(key, value)
    cls.__init__ = __init__


def _escaped(cls, props):
    """A widget that always reads markup gets its text escaped instead."""
    original = cls.__init__

    def __init__(self, *args, **kwargs):
        for prop in props:
            if prop in kwargs:
                kwargs[prop] = _escape(kwargs[prop])
        original(self, *args, **kwargs)
    cls.__init__ = __init__
    for prop in props:
        name = "set_" + prop
        setter = getattr(cls, name)
        setattr(cls, name, lambda self, value, _set=setter:
                _set(self, _escape(value)))


def install():
    global _done
    if _done:
        return
    _done = True
    # every row kind inherits this one: action, expander, switch, entry …
    _plain_by_default(Adw.PreferencesRow)
    _plain_by_default(Adw.Toast)
    _escaped(Adw.PreferencesGroup, ("title", "description"))
    _escaped(Adw.StatusPage, ("description",))


install()
