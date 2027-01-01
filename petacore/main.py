"""Petacore application entry point."""

import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib  # noqa: E402

from .config import config  # noqa: E402
from .i18n import translator as _  # noqa: E402
from .window import PetacoreWindow  # noqa: E402

APP_ID = "io.petacore.Petacore"
from . import __version__ as VERSION  # noqa: E402


class PetacoreApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        from .i18n import apply_direction, start_language
        language = start_language(config)
        _.set_language(language)
        apply_direction(language)          # Arabic mirrors the whole window
        self._add_action("new-project", lambda: self.win.show_new_project())
        self._add_action("preferences", lambda: self.win.show_preferences())
        self._add_action("about", self._show_about)
        self._add_action("quit", self.quit)
        self.set_accels_for_action("app.quit", ["<Ctrl>Q"])
        self.set_accels_for_action("app.new-project", ["<Ctrl>N"])
        self.set_accels_for_action("app.preferences", ["<Ctrl>comma"])

    def _add_action(self, name, callback):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda *a: callback())
        self.add_action(action)

    def do_activate(self):
        style = Adw.StyleManager.get_default()
        style.set_color_scheme({
            "system": Adw.ColorScheme.DEFAULT,
            "light": Adw.ColorScheme.FORCE_LIGHT,
            "dark": Adw.ColorScheme.FORCE_DARK,
        }.get(config.get("theme"), Adw.ColorScheme.DEFAULT))

        self._load_css()
        from gi.repository import Gtk
        Gtk.Window.set_default_icon_name(APP_ID)

        win = self.get_active_window()
        if not win:
            win = PetacoreWindow(self)
        self.win = win
        win.present()

    def _load_css(self):
        from gi.repository import Gdk, Gtk
        css = b"""
        vte-terminal.petacore-terminal {
            padding: 12px;
            background-color: #300a24;
        }
        scrolledwindow.petacore-terminal-frame {
            border-radius: 0;
            background-color: #300a24;
        }
        scrolledwindow.petacore-terminal-frame undershoot,
        scrolledwindow.petacore-terminal-frame overshoot {
            background: none;
        }
        popover.petacore-preview-pop > contents,
        popover.petacore-preview-pop > arrow {
            background-color: #1e1e1e;
            padding: 0;
        }
        box.petacore-preview {
            background-color: #1e1e1e;
            border-radius: 12px;
        }
        box.petacore-preview label {
            color: #f2f2f2;
        }
        box.petacore-preview label.dim-label {
            color: #9a9a9a;
        }
        window, popover, tooltip, headerbar {
            font-family: "Ubuntu", sans-serif;
        }
        textview.petacore-editor,
        textview.petacore-editor text,
        label.monospace {
            font-family: "Ubuntu Mono", monospace;
        }
        /* Overview page: set like an article on the Petacomm site - light
           type, thin lines, square corners, purple only on the button.
           Colours follow the theme; nothing here assumes a dark window. */
        .petacore-overview {
            background-color: @view_bg_color;
            color: @window_fg_color;
        }
        .petacore-row {
            padding: 34px 0;
            border-top: 1px solid alpha(currentColor, 0.16);
        }
        .petacore-row:first-child {
            padding-top: 0;
            border-top: none;
        }
        .petacore-title {
            font-size: 34pt;
            font-weight: 300;
        }
        .petacore-figure {
            font-size: 26pt;
            font-weight: 300;
        }
        .petacore-lead {
            font-size: 13pt;
            color: alpha(currentColor, 0.85);
        }
        .petacore-label {
            font-size: 11pt;
        }
        .petacore-note {
            font-size: 11pt;
            color: alpha(currentColor, 0.75);
        }
        .petacore-track {
            background-color: alpha(currentColor, 0.10);
        }
        .petacore-item {
            padding: 11px 0;
            border-bottom: 1px solid alpha(currentColor, 0.10);
        }
        .petacore-item:last-child {
            border-bottom: none;
        }
        .petacore-overview flowboxchild {
            padding: 0;
        }
        .petacore-card-preview {
            border: 1px solid alpha(currentColor, 0.16);
        }
        button.petacore-primary,
        button.petacore-link {
            border-radius: 0;
            padding: 10px 20px;
            font-weight: 400;
            box-shadow: none;
        }
        button.petacore-primary {
            background: #781fb4;
            color: #ffffff;
        }
        button.petacore-primary:hover  { background: #8a2fc8; }
        button.petacore-primary:active { background: #65199a; }
        button.petacore-link {
            background: none;
            color: @window_fg_color;
        }
        button.petacore-link:hover {
            text-decoration: underline;
        }
        button.petacore-primary:focus-visible,
        button.petacore-link:focus-visible {
            outline: 2px solid @window_fg_color;
            outline-offset: 2px;
        }

        /* Operation progress, at the foot of the sidebar. Deliberately
           plain: it reports status and should not compete with the
           navigation above it. */
        .petacore-operation-label {
            font-size: 9pt;
            color: alpha(currentColor, 0.75);
        }

        /* A word left in that place for five seconds, such as "nothing to
           send": two slow breaths, so the change is noticed without being
           loud. GTK leaves it still when animations are turned off. */
        @keyframes petacore-breathe {
            0%   { opacity: 1; }
            50%  { opacity: 0.35; }
            100% { opacity: 1; }
        }
        .petacore-breathing {
            animation: petacore-breathe 2.5s ease-in-out 2;
        }

        /* Veils used for the soft light/dark cross-dissolve. */
        .petacore-veil-light { background-color: #fafafa; }
        .petacore-veil-dark  { background-color: #1e1e1e; }

        /* The theme's own colours: with a fixed dark ground, the text of
           a light desktop was black on black. */
        window.petacore-setup {
            background-color: @window_bg_color;
        }
        window.petacore-setup headerbar {
            background-color: @window_bg_color;
            box-shadow: none;
        }
        .petacore-setup-card {
            background-color: @card_bg_color;
            border-radius: 16px;
        }
        window.petacore-setup,
        window.petacore-setup * {
            font-family: "Ubuntu", sans-serif;
        }
        .petacore-slogan {
            font-family: "Ubuntu", sans-serif;
            color: #ffffff;
            letter-spacing: 2px;
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(
                display, provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _show_about(self):
        about = Adw.AboutWindow(
            transient_for=self.get_active_window(),
            application_name="Petacore",
            application_icon="io.petacore.Petacore",
            version=VERSION,
            developer_name="Petacore",
            license_type=Gtk.License.GPL_3_0_ONLY,
            comments=_("about_comment"),
            website="https://github.com",
        )
        about.present()


def main():
    app = PetacoreApp()
    # GTK rejects command-line options it doesn't recognise and exits. The
    # flags that once chose between two interfaces (--gnome / --kde …) can
    # still come from an old shortcut, so they are dropped, not refused.
    own_flags = {"--gnome", "--gtk", "--kde", "--qt"}
    argv = [a for a in sys.argv if a not in own_flags]
    return app.run(argv)


if __name__ == "__main__":
    sys.exit(main())
