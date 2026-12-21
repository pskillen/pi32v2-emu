"""Optional local GTK 4 frontend. All session calls run on the GTK thread."""
from time import monotonic

from .viewer import Controller


class Keyboard:
    """Keep a binding until a physical release, even across focus changes."""
    def __init__(self, control):
        self.control = control
        self.physical = {}

    def press(self, code, name, focus):
        if code in self.physical:
            return True
        key = self.control.shortcuts.get(name.casefold())
        if focus is not None and name in ("space", "Return", "KP_Enter"):
            key = focus
        if key is None:
            return False
        self.physical[code] = name
        self.control.down(code, key)
        return True

    def release(self, code):
        self.physical.pop(code, None)
        self.control.up(code)


def show(session):
    """Open one blocking local window. Propagate adapter failures to the caller."""
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_foreign("cairo")
        from gi.repository import Gtk, Gdk, GdkPixbuf, GLib
        import cairo
    except (ImportError, ValueError) as exc:
        raise SystemExit("Viewer needs GTK 4, PyGObject, GdkPixbuf and Python Cairo bindings") from exc
    if not Gtk.init_check() or not Gdk.Display.get_default():
        raise SystemExit("Viewer needs a graphical display")

    control = Controller(session)
    bindings = Keyboard(control)
    loop = GLib.MainLoop()
    window = Gtk.Window(title=session.name, default_width=840, default_height=600)
    layout = Gtk.Box(spacing=18)
    window.set_child(layout)
    canvas = Gtk.DrawingArea(hexpand=True, vexpand=True, content_width=180)
    layout.append(canvas)
    scroll = Gtk.ScrolledWindow(min_content_width=310, hexpand=False)
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    layout.append(scroll)
    side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                   margin_top=24, margin_bottom=24, margin_end=18)
    scroll.set_child(side)

    def label(text, style):
        widget = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=30)
        widget.add_css_class(style)
        side.append(widget)
        return widget

    label(session.name, "title-2")
    actions = Gtk.Box(spacing=6, homogeneous=True)
    side.append(actions)
    toggle = Gtk.Button(label="Pause")
    step = Gtk.Button(label="Step")
    reset = Gtk.Button(label="Reset")
    for button in (toggle, step, reset):
        actions.append(button)
    status = label("", "monospace")
    side.append(Gtk.Separator())
    label("Keypad", "heading")
    buttons = {}
    errors = []

    def guarded(callback):
        # GTK would otherwise log an exception and keep dispatching slices.
        def call(*args):
            if errors:
                return False
            try:
                return callback(*args)
            except Exception as exc:
                errors.append(exc)
                loop.quit()
                return False
        return call

    def pixbuf(frame):
        return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(frame.pixels),
                                               GdkPixbuf.Colorspace.RGB, False, 8,
                                               frame.width, frame.height, frame.width*3)

    skin = session.skin
    artwork = pixbuf(skin.image) if skin else None
    frame = control.frame()
    display = pixbuf(frame)

    def paint(cr, image, box, nearest):
        x, y, w, h = box
        cr.save()
        cr.rectangle(x, y, w, h)
        cr.clip()
        cr.translate(x, y)
        cr.scale(w/image.get_width(), h/image.get_height())
        Gdk.cairo_set_source_pixbuf(cr, image, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_NEAREST if nearest else cairo.FILTER_BILINEAR)
        cr.paint()
        cr.restore()

    @guarded
    def draw(widget, cr, width, height):
        cr.set_source_rgb(.085, .095, .115)
        cr.paint()
        if width <= 0 or height <= 0:
            return
        if skin:
            box = skin.fit(width, height)
            paint(cr, artwork, box, False)
            lcd = skin.lcd.within(box)
            for key, region in skin.buttons:
                if key in control.held or buttons[key].has_visible_focus():
                    cr.rectangle(*region.within(box))
                    if key in control.held:
                        cr.set_source_rgba(.1, .8, 1, .4)
                        cr.fill_preserve()
                    cr.set_source_rgb(.25, .9, 1)
                    cr.set_line_width(2)
                    cr.stroke()
        else:
            scale = min(width/frame.width, height/frame.height)
            scale = int(scale) or scale
            w, h = frame.width*scale, frame.height*scale
            lcd = ((width-w)//2, (height-h)//2, w, h)
        paint(cr, display, lcd, True)

    canvas.set_draw_func(draw)

    def refresh(force=False):
        nonlocal frame, display
        latest = control.frame()
        if latest != frame:
            frame = latest
            display = pixbuf(frame)
            canvas.queue_draw()
        if force:
            canvas.queue_draw()
        toggle.set_label("Pause" if control.running else "Run")
        toggle.set_sensitive(not control.reason)
        step.set_sensitive(not control.running and not control.reason)
        state = control.reason or ("Running" if control.running else "Paused")
        status.set_text(f"{state}\n{control.steps:,} steps\n{control.counts:,} counts")

    def highlight():
        text = "Holding " + ", ".join(sorted(control.held)) if control.held else "No keys held"
        if bindings.physical and not control.held:
            text += "\nRelease to rearm: " + ", ".join(bindings.physical.values())
        held.set_text(text)
        for key, widget in buttons.items():
            if key in control.held:
                widget.add_css_class("suggested-action")
            else:
                widget.remove_css_class("suggested-action")
        canvas.queue_draw()

    def release(source, *_):
        control.up(source)
        highlight()

    def pointer(widget, key=None):
        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        @guarded
        def press(gesture, count, x, y):
            target = key or skin.hit(widget.get_width(), widget.get_height(), x, y)
            if target:
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                if key:
                    widget.grab_focus()
                control.down(gesture, target)
                highlight()

        click.connect("pressed", press)
        click.connect("released", guarded(release))
        click.connect("cancel", guarded(release))
        widget.add_controller(click)

    if skin:
        pointer(canvas)
    for keys in session.keys:
        row = Gtk.Box(spacing=4, homogeneous=True)
        side.append(row)
        for key in keys:
            button = Gtk.Button(label=key.label)
            buttons[key.id] = button
            row.append(button)
            if key.shortcut:
                button.set_tooltip_text(key.shortcut)
            pointer(button, key.id)
            button.connect("notify::has-focus", lambda *_: canvas.queue_draw())
    held = label("No keys held", "monospace")
    label("Click and hold, or use Tab and hold Space.", "dim-label")
    shortcuts = [f"{k.label} · {k.shortcut}" for row in session.keys for k in row
                 if k.shortcut and k.label.casefold() != k.shortcut.casefold()]
    if shortcuts:
        label("Shortcuts\n" + "\n".join(shortcuts), "dim-label")

    keyboard = Gtk.EventControllerKey()
    keyboard.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    @guarded
    def pressed(event, value, code, state):
        focus = next((k for k, b in buttons.items() if b.has_focus()), None)
        if bindings.press(code, Gdk.keyval_name(value) or "", focus):
            highlight()
            return True
        return False

    @guarded
    def released(event, value, code, state):
        bindings.release(code)
        highlight()

    keyboard.connect("key-pressed", pressed)
    keyboard.connect("key-released", released)
    window.add_controller(keyboard)

    @guarded
    def focus_changed(*_):
        if not window.is_active():
            control.release()
            highlight()

    window.connect("notify::is-active", focus_changed)

    @guarded
    def action(button):
        if button is reset:
            control.reset()
            highlight()
        elif button is step:
            control.step()
            highlight()
        elif control.running:
            control.pause()
        else:
            control.resume(monotonic())
        refresh(True)

    for button in (toggle, step, reset):
        button.connect("clicked", action)

    next_frame = 0

    @guarded
    def tick():
        nonlocal next_frame
        if control.running:
            now = monotonic()
            control.tick(now)
            if now >= next_frame or not control.running:
                refresh()
                next_frame = now + 1/30
                if not control.running:
                    highlight()
        return True

    def close(*_):
        loop.quit()
        return True

    window.connect("close-request", close)
    control.resume(monotonic())
    refresh(True)
    timer = GLib.timeout_add(6, tick)
    try:
        window.present()
        loop.run()
    finally:
        if GLib.MainContext.default().find_source_by_id(timer):
            GLib.source_remove(timer)
        control.pause()
        try:
            control.release()
        except Exception as exc:
            if not errors:
                raise
            errors[0].add_note(f"Key cleanup failed: {exc!r}")
        finally:
            window.destroy()
    if errors:
        raise errors[0]
