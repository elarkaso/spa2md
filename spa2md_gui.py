#!/usr/bin/env python3
"""
spa2md_gui.py - grafické rozhraní pro spa2md.py.

Formulář vzniká přímo z přepínačů spa2md.py (build_parser), takže ukazuje všechny
možnosti i s nápovědou a nový přepínač se v něm objeví sám. Na očích je jen adresa,
složka, akce a prohlížeč; ostatní přepínače a příkaz pro terminál jsou v rozbalovacích
částech. Tlačítko Spustit pustí spa2md.py jako samostatný proces se stejnými argumenty
jako příkaz pro terminál; jeho výpis běží v okně a Enter po přihlášení nahrazuje
tlačítko Pokračovat.

Spuštění:  python spa2md_gui.py
"""
import base64
import codecs
import json
import math
import os
import queue
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont
except ImportError:
    sys.exit("Chybí Tk pro Python. Debian/Ubuntu: sudo apt install python3-tk, "
             "macOS (Homebrew): brew install python-tk")
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "spa2md.py")
SETTINGS = os.path.join(os.path.expanduser("~"), ".spa2md-gui.json")
DEFAULT_CDP = "http://localhost:9222"

# přepínače s vlastním ovládáním v horní části okna; ostatní se generují do záložek
TOP = {"help", "url", "out", "inspect", "cdp"}
# s --cdp spa2md nespouští vlastní prohlížeč, tyhle přepínače pak nemají účinek
OWN_BROWSER_ONLY = {"profile", "no_login_prompt", "headless", "stealth", "scale"}
FOLDERS = {"profile"}

SELECTOR_RE = re.compile(r'^\s*--selector "(.+?)"\s{3}\[')  # návrh z výpisu --inspect
PAGE_RE = re.compile(r"^\[(\d+)\] (\S+)")
ERROR_RE = re.compile(r"^\s*(!|Traceback|\w*(Error|Exception)\b|Nestaženo|Google odmítl)|\berror:")
WARN_RE = re.compile(r"^\s*(Pozn\.|Vynecháno|robots\.txt|Google Chrome nenalezen)")

# barvy z assets/banner.svg
INK = "#1E1B4B"         # pozadí banneru vlevo: hlavička, konzole, text
INK_TEAL = "#0F3B3A"    # pozadí banneru vpravo
INDIGO = "#4F46E5"      # přechod v logu: indigová...
TEAL = "#0EA5A4"        # ...do tyrkysové
MINT = "#5EEAD4"        # „2“ v názvu
LAVENDER = "#C7D2FE"    # podtitulek
PERIWINKLE = "#E0E7FF"  # štítky
SLATE = "#94A3B8"       # řádky textu v ikoně
# doplňkové odstíny téže palety
WHITE = "#FFFFFF"
BG = "#F8FAFC"
CODE = "#F1F5F9"
LINE = "#E2E8F0"
BORDER = "#CBD5E1"
MUTED = "#64748B"
TINT = "#EEF2FF"
INDIGO_HOVER, INDIGO_PRESS = "#4338CA", "#3730A3"
TEAL_HOVER, TEAL_PRESS = "#0D9488", "#0F766E"
ROSE, ROSE_HOVER, ROSE_PRESS, ROSE_OFF = "#E11D48", "#BE123C", "#9F1239", "#FECDD3"
NIGHT_HOVER, NIGHT_PRESS, NIGHT_LINE = "#2B2768", "#37327F", "#2E2A66"

UI_FONTS = ("Segoe UI", "Inter", "Cantarell", "Ubuntu", "Noto Sans", "Open Sans", "Roboto",
            "Lato", "DejaVu Sans")
MONO_FONTS = ("Cascadia Mono", "JetBrains Mono", "SF Mono", "Menlo", "Consolas", "Noto Sans Mono",
              "DejaVu Sans Mono", "Ubuntu Mono", "Liberation Mono")


def line_tag(line):
    if SELECTOR_RE.match(line):
        return "selector"
    if line.lstrip().startswith(">>>"):
        return "prompt"
    if ERROR_RE.search(line):
        return "error"
    if WARN_RE.match(line):
        return "warn"
    if PAGE_RE.match(line):
        return "page"
    if line.startswith("Hotovo"):
        return "ok"
    return None


def quote(arg):
    """Argument pro terminál: POSIX shell jednoduché uvozovky, Windows dvojité (viz NAVOD.md)."""
    if os.name != "nt":
        return shlex.quote(arg)
    return arg if re.fullmatch(r"[\w./:=+-]+", arg) else '"' + arg.replace('"', '\\"') + '"'


def child_python():
    """Interpret pro spa2md.py. pythonw.exe na Windows nemá standardní výstup, vezme se python.exe."""
    exe = sys.executable
    if os.name == "nt" and os.path.basename(exe).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(console):
            return console
    return exe


def detached():
    """Windows: bez konzolového okna. POSIX: vlastní skupina procesů (Zastavit ukončí i driver)."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def terminate(proc, force=False):
    """Ukončí spa2md i Playwright driver; driver při SIGTERM zavře prohlížeč, který spustil."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        proc.terminate()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        pass


def find_chrome():
    if os.name == "nt":
        cands = [os.path.join(os.environ[v], "Google", "Chrome", "Application", "chrome.exe")
                 for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if v in os.environ]
    elif sys.platform == "darwin":
        app = "Google Chrome.app/Contents/MacOS/Google Chrome"
        cands = ["/Applications/" + app, os.path.expanduser("~/Applications/" + app)]
    else:
        cands = [shutil.which(n) for n in
                 ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def set_enabled(widget, on):
    if isinstance(widget, tk.Text):
        widget.configure(state="normal" if on else "disabled", foreground=INK if on else SLATE,
                         background=WHITE if on else CODE)
    else:
        widget.state(["!disabled"] if on else ["disabled"])


def asset(name):
    """Obrázek ze složky assets; None, když okno běží bez ní (zkopírované jen skripty)."""
    path = os.path.join(HERE, "assets", name)
    return tk.PhotoImage(file=path) if os.path.isfile(path) else None


def text_style(bg, fg=INK, select=LAVENDER, select_fg=INK):
    """Plochý tk.Text bez rámečku; rámeček a zaoblení dodává rodičovský rámec."""
    return dict(background=bg, foreground=fg, insertbackground=fg, selectbackground=select,
                selectforeground=select_fg, inactiveselectbackground=select, relief="flat",
                borderwidth=0, highlightthickness=0)


def changes(n):
    return f"{n} " + ("změna" if n == 1 else "změny" if 2 <= n <= 4 else "změn")


# ---------- kreslení prvků vzhledu ----------
# Tk 8.6 neumí zaoblené rohy ani vyhlazené tvary. Tlačítka, pole, přepínače a šipky jsou
# proto obrázky PNG: tvar je dán vzdáleností od okraje (záporná uvnitř), z ní vychází krytí
# pixelu, takže hrany jsou vyhlazené. Obrázky se rovnou skládají na barvu pozadí, na kterém
# leží: poloprůhledný obrázek Tk na X11 při každém kreslení míchá s obsahem okna přes
# XGetImage, což u natahovaných prvků (dlaždice po dlaždici) okno zamrazí.

def _rgb(color):
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _mix(a, b, t):
    """Barva mezi a a b, t = 0..1."""
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(_rgb(a), _rgb(b)))


def rounded(x0, y0, x1, y1, r):
    cx, cy, hw, hh = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2 - r, (y1 - y0) / 2 - r

    def dist(x, y):
        qx, qy = abs(x - cx) - hw, abs(y - cy) - hh
        return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r
    return dist


def disc(cx, cy, r):
    return lambda x, y: math.hypot(x - cx, y - cy) - r


def stroke(points, width):
    """Lomená čára s kulatými konci."""
    segments = list(zip(points, points[1:]))

    def dist(x, y):
        d = math.inf
        for (ax, ay), (bx, by) in segments:
            dx, dy = bx - ax, by - ay
            t = min(max(((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy), 0.0), 1.0)
            d = min(d, math.hypot(x - ax - t * dx, y - ay - t * dy))
        return d - width / 2
    return dist


def paint(w, h, layers, bg=None):
    """Vrstvy (tvar, barva, krytí) přes sebe, případně na neprůhledné pozadí -> řádky RGBA."""
    layers = [(dist, _rgb(color), alpha) for dist, color, alpha in layers]
    base = (*_rgb(bg), 1.0) if bg else (0.0, 0.0, 0.0, 0.0)
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            r, g, b, a = base  # barva vynásobená krytím
            for dist, (cr, cg, cb), alpha in layers:
                cover = min(max(0.5 - dist(x + 0.5, y + 0.5), 0.0), 1.0) * alpha
                if cover:
                    k = 1 - cover
                    r, g, b, a = cr * cover + r * k, cg * cover + g * k, cb * cover + b * k, cover + a * k
            row += bytes((round(r / a), round(g / a), round(b / a), round(a * 255))) if a else bytes(4)
        rows.append(bytes(row))
    return rows


def png(w, h, rows):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\0" + row for row in rows)  # filtr řádku PNG: žádný
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Theme:
    """Vzhled v barvách banneru: motiv clam, jehož rámečky nahrazují vykreslené obrázky.

    Rozměry se násobí měřítkem obrazovky, na HiDPI tak prvky nejsou drobné. Stav „user1“
    značí fokus z klávesnice (Tab): jen tehdy dostane tlačítko prstenec, po kliknutí myší ne.
    """

    def __init__(self, root):
        self.root = root
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        self.images = []  # Tk obrázek bez živého odkazu zmizí
        self.style = ttk.Style(root)
        self.style.theme_use("clam")
        root.configure(background=BG)
        self._fonts()
        self._widgets()
        px = self.px
        self.chevron = {False: self.icon(20, 16, ((6, 4), (10, 8), (6, 12)), MUTED),
                        True: self.icon(20, 16, ((4, 6), (8, 10), (12, 6)), MUTED)}
        self.dots = {name: self.photo(px(10), px(10), [(disc(5 * self.scale, 5 * self.scale,
                                                            4 * self.scale), color, 1)], INK)
                     for name, color in (("idle", SLATE), ("run", TEAL), ("run2", MINT),
                                         ("wait", "#FBBF24"), ("ok", "#34D399"), ("error", "#FB7185"))}
        root.bind_all("<KeyRelease-Tab>", self._keyboard_focus, add="+")
        root.bind_all("<KeyRelease-ISO_Left_Tab>", self._keyboard_focus, add="+")
        root.bind_all("<FocusOut>", self._focus_out, add="+")

    def px(self, v):
        return max(1, round(v * self.scale)) if v else 0

    @staticmethod
    def _keyboard_focus(event):
        if isinstance(event.widget, ttk.Widget):
            event.widget.state(["user1"])

    @staticmethod
    def _focus_out(event):
        if isinstance(event.widget, ttk.Widget):
            event.widget.state(["!user1"])

    def _fonts(self):
        families = set(tkfont.families(self.root))
        mac = sys.platform == "darwin"  # systémové písmo macOS je moderní samo

        def pick(names):
            return next((n for n in names if n in families), None)
        ui, mono = None if mac else pick(UI_FONTS), pick(MONO_FONTS)
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont",
                     "TkFixedFont"):
            font = tkfont.nametofont(name)
            family = mono if name == "TkFixedFont" else ui
            if family:
                font.configure(family=family)
            if not mac:
                font.configure(size=10)
        base, fixed = tkfont.nametofont("TkDefaultFont"), tkfont.nametofont("TkFixedFont")
        size = abs(base.actual("size"))

        def derive(font, **kw):
            copy = font.copy()
            copy.configure(**kw)
            return copy
        self.bold = derive(base, weight="bold")
        self.small_bold = derive(base, size=size - 1, weight="bold")
        self.headline = derive(base, size=size * 2, weight="bold")
        self.subtitle = derive(base, size=size + 1)
        self.mono_bold = derive(fixed, weight="bold")

    # ---------- obrázky ----------

    def image(self, w, h, rows):
        img = tk.PhotoImage(master=self.root, data=base64.b64encode(png(w, h, rows)))
        self.images.append(img)
        return img

    def photo(self, w, h, layers, bg=None):
        return self.image(w, h, paint(w, h, layers, bg))

    @staticmethod
    def stretch(rows, b, c, wide=True):
        """Rozšíří střed 9-slice obrázku s okrajem b na c pixelů: Tk pak kreslí méně dlaždic."""
        if wide:
            rows = [row[:b * 4] + row[b * 4:b * 4 + 4] * c + row[-b * 4:] for row in rows]
        return rows[:b] + rows[b:b + 1] * c + rows[-b:]

    def box(self, fill=None, border=None, ring=None, r=8, m=3, bg=BG):
        """Obdélník na pozadí bg pro natažení do libovolné velikosti: zaoblení r, 1px okraj
        a prstenec fokusu v lemu m (lem mají všechny stavy, aby prvek neposkakoval)."""
        r, m, t = self.px(r), self.px(m), self.px(1)
        n = 2 * (r + m) + 2
        layers = []
        if ring:
            layers.append((rounded(0, 0, n, n, r + m), ring, 0.3))
        if border:
            layers.append((rounded(m, m, n - m, n - m, r), border, 1))
        if fill:
            i = m + t if border else m
            layers.append((rounded(i, i, n - i, n - i, r - (i - m)), fill, 1))
        c = self.px(64)
        return self.image(2 * (r + m) + c, 2 * (r + m) + c, self.stretch(paint(n, n, layers, bg), r + m, c))

    def icon(self, w, h, points, color, bg=None, width=1.6):
        s = self.scale
        return self.photo(self.px(w), self.px(h), [(stroke([(x * s, y * s) for x, y in points], width * s),
                                                    color, 1)], bg)

    def switch(self, on, track, ring=None, knob=WHITE):
        w, h, m = self.px(34), self.px(20), self.px(3)
        k = h / 2
        layers = [(rounded(0, 0, w + 2 * m, h + 2 * m, k + m), ring, 0.3)] if ring else []
        layers += [(rounded(m, m, m + w, m + h, k), track, 1),
                   (disc(m + (w - k if on else k), m + k, k - self.px(3)), knob, 1)]
        return self.photo(w + 2 * m, h + 2 * m, layers, BG)

    def element(self, name, base, *states, border=0, pad=0, size=(0, 0)):
        """Prvek z obrázků podle stavu (první shoda vyhrává). S border se natahuje jako 9-slice
        a nejmenší rozměr je size, ne velikost obrázku (ta je kvůli rychlému kreslení velká)."""
        opts = ({"border": border, "sticky": "nsew", "width": size[0], "height": size[1]} if border
                else {"sticky": ""})
        self.style.element_create(name, "image", str(base),
                                  *[(*spec[:-1], str(spec[-1])) for spec in states],
                                  padding=pad, **opts)

    # ---------- styly ----------

    def _widgets(self):
        st, px, box = self.style, self.px, self.box
        m = px(3)
        edge = px(8) + m  # nenatahovaný okraj obrázků s r=8
        st.configure(".", background=BG, foreground=INK, bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                     troughcolor=BG, focuscolor=INDIGO, selectbackground=LAVENDER, selectforeground=INK,
                     insertcolor=INK, fieldbackground=WHITE, font="TkDefaultFont")
        # clam při najetí myší mění pozadí prvků; pod zaoblenými rohy by bylo vidět
        st.map(".", background=[], foreground=[("disabled", SLATE)], selectbackground=[],
               selectforeground=[])
        for name in ("TButton", "TCheckbutton", "TRadiobutton", "TNotebook.Tab"):
            st.map(name, background=[], lightcolor=[], darkcolor=[], bordercolor=[])

        st.configure("Hint.TLabel", foreground=MUTED)
        st.configure("Caption.TLabel", font=self.bold)
        st.configure("Option.TLabel", font="TkFixedFont")
        st.configure("Night.TFrame", background=INK)
        st.configure("Night.TLabel", background=INK, foreground=PERIWINKLE)

        # tlačítka: (styl, prvek, výplň, najetí, stisk, zakázané, okraj, okraj při najetí, písmo, pozadí)
        buttons = (
            ("TButton", "Plain.pill", WHITE, CODE, LINE, CODE, BORDER, SLATE, INK, BG),
            ("Accent.TButton", "Accent.pill", INDIGO, INDIGO_HOVER, INDIGO_PRESS, LAVENDER, None, None,
             WHITE, BG),
            ("Danger.TButton", "Danger.pill", ROSE, ROSE_HOVER, ROSE_PRESS, ROSE_OFF, None, None, WHITE, BG),
            ("Teal.TButton", "Teal.pill", TEAL, TEAL_HOVER, TEAL_PRESS, NIGHT_LINE, None, None, WHITE, INK),
            ("Ghost.TButton", "Ghost.pill", None, TINT, PERIWINKLE, None, None, None, MUTED, BG),
            ("Night.TButton", "Night.pill", None, NIGHT_HOVER, NIGHT_PRESS, None, None, None, LAVENDER, INK),
        )
        for name, el, fill, hover, press, off, line, hover_line, fg, bg in buttons:
            ring = MINT if bg == INK else INDIGO
            self.element(el, box(fill, line, bg=bg), ("disabled", box(off, line and LINE, bg=bg)),
                         ("pressed", box(press, hover_line, bg=bg)),
                         ("active", box(hover, hover_line or line, bg=bg)),
                         ("focus user1", box(fill or hover, line and INDIGO, ring, bg=bg)), border=edge, pad=m)
            st.layout(name, [(el, {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
            st.configure(name, foreground=fg, background=bg)
        st.configure("TButton", padding=(px(16), px(7)), width=0, anchor="center")
        for name in ("Accent.TButton", "Danger.TButton", "Teal.TButton"):
            st.configure(name, font=self.bold)
            st.map(name, foreground=[("disabled", WHITE)])
        st.configure("Ghost.TButton", padding=(px(8), px(4)))
        st.map("Ghost.TButton", foreground=[("disabled", SLATE), ("active", INDIGO)])
        st.map("Night.TButton", foreground=[("active", WHITE)])
        st.layout("Section.TButton", st.layout("Ghost.TButton"))
        st.configure("Section.TButton", foreground=INK, font=self.bold, anchor="w",
                     padding=(px(4), px(5), px(10), px(5)))
        st.map("Section.TButton", foreground=[("active", INDIGO)])

        # pole: Entry, Spinbox a rámeček kolem tk.Text (ten stav focus dostává ručně)
        self.element("Round.field", box(WHITE, BORDER), ("disabled", box(CODE, LINE)),
                     ("focus", box(WHITE, INDIGO, INDIGO)), ("hover", box(WHITE, SLATE)),
                     border=edge, pad=m + px(1))
        st.layout("TEntry", [("Round.field", {"sticky": "nsew", "children": [
            ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
        st.configure("TEntry", padding=(px(10), px(7)))
        st.layout("Field.TFrame", [("Round.field", {"sticky": "nsew"})])

        up, down = ((5, 7), (9, 3), (13, 7)), ((5, 3), (9, 7), (13, 3))
        self.element("Spin.uparrow", self.icon(18, 10, up, MUTED, WHITE),
                     ("disabled", self.icon(18, 10, up, BORDER, CODE)))
        self.element("Spin.downarrow", self.icon(18, 10, down, MUTED, WHITE),
                     ("disabled", self.icon(18, 10, down, BORDER, CODE)))
        st.layout("TSpinbox", [("Round.field", {"sticky": "nsew", "children": [
            ("null", {"side": "right", "sticky": "", "children": [
                ("Spin.uparrow", {"side": "top", "sticky": "e"}),
                ("Spin.downarrow", {"side": "bottom", "sticky": "e"})]}),
            ("Spinbox.padding", {"sticky": "nsew", "children": [("Spinbox.textarea", {"sticky": "nsew"})]})]})])
        st.configure("TSpinbox", padding=(px(10), px(7), px(2), px(7)), arrowsize=px(10))

        # plochy: blok kódu, konzole, segmentový přepínač
        self.element("Code.box", box(CODE, m=0), border=px(8))
        st.layout("Code.TFrame", [("Code.box", {"sticky": "nsew"})])
        self.element("Console.card", box(INK, r=12, m=0), border=px(12))
        st.layout("Console.TFrame", [("Console.card", {"sticky": "nsew"})])
        self.element("Seg.track", box(TINT, r=10, m=0), border=px(10))
        st.layout("Seg.TFrame", [("Seg.track", {"sticky": "nsew"})])

        self.element("Seg.button", box(m=0, bg=TINT),
                     ("selected focus user1", box(WHITE, INDIGO, m=0, bg=TINT)),
                     ("selected", box(WHITE, LAVENDER, m=0, bg=TINT)),
                     ("focus user1", box(PERIWINKLE, INDIGO, m=0, bg=TINT)),
                     ("active", box(PERIWINKLE, m=0, bg=TINT)), border=px(8))
        st.layout("Seg.TRadiobutton", [("Seg.button", {"sticky": "nsew", "children": [
            ("Radiobutton.padding", {"sticky": "nsew", "children": [("Radiobutton.label", {"sticky": ""})]})]})])
        # svisle stejně vysoké jako pole vedle (lem m + okraj 1px + 7px odsazení = stopa 3px + 8px)
        st.configure("Seg.TRadiobutton", background=TINT, foreground=MUTED, padding=(px(12), px(8)))
        st.map("Seg.TRadiobutton", foreground=[("selected", INDIGO), ("active", INK)])

        self.element("Switch.indicator", self.switch(False, BORDER),
                     ("disabled selected", self.switch(True, LAVENDER, knob=BG)),
                     ("disabled", self.switch(False, LINE, knob=BG)),
                     ("selected focus user1", self.switch(True, INDIGO, INDIGO)),
                     ("selected active", self.switch(True, INDIGO_HOVER)),
                     ("selected", self.switch(True, INDIGO)),
                     ("focus user1", self.switch(False, BORDER, INDIGO)),
                     ("active", self.switch(False, SLATE)))
        st.layout("Switch.TCheckbutton", [("Checkbutton.padding", {"sticky": "nsew", "children": [
            ("Switch.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.label", {"side": "left", "sticky": "nsew"})]})])
        st.configure("Switch.TCheckbutton", padding=0)

        st.configure("TNotebook", borderwidth=0, tabmargins=0, bordercolor=BG, lightcolor=BG, darkcolor=BG)
        self.element("Tab.pill", box(m=0), ("selected", box(TINT, m=0)), ("active", box(CODE, m=0)),
                     border=px(8))
        st.layout("TNotebook.Tab", [("Tab.pill", {"sticky": "nsew", "children": [
            ("Notebook.padding", {"sticky": "nsew", "children": [("Notebook.label", {"sticky": ""})]})]})])
        st.configure("TNotebook.Tab", padding=(px(12), px(6)), foreground=MUTED, borderwidth=0)
        st.map("TNotebook.Tab", foreground=[("selected", INDIGO), ("active", INK)],
               padding=[("selected", (px(12), px(6)))], expand=[("selected", 0)])

        self.element("Badge.pill", box(PERIWINKLE, m=0), border=px(8))
        st.layout("Badge.TLabel", [("Badge.pill", {"sticky": "nsew", "children": [
            ("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": "nsew"})]})]})])
        st.configure("Badge.TLabel", foreground=INDIGO_PRESS, font=self.small_bold, padding=(px(8), px(2)))

        w, m2, c = px(10), px(2), px(24)
        r = (w - 2 * m2) // 2
        n = 2 * (r + m2) + 2
        for name, trough, thumb, hover in (("Code", CODE, BORDER, SLATE), ("Night", INK, "#3B3680", "#5A54A6")):
            def pill(color, trough=trough):
                rows = paint(w, n, [(rounded(m2, m2, w - m2, n - m2, r), color, 1)], trough)
                return self.image(w, n - 2 + c, self.stretch(rows, r + m2, c, wide=False))
            hot = pill(hover)
            self.element(f"{name}.Vertical.Scrollbar.thumb", pill(thumb), ("pressed", hot), ("active", hot),
                         ("hover", hot), border=r + m2, size=(w, px(32)))
            st.layout(f"{name}.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                (f"{name}.Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
            st.configure(f"{name}.Vertical.TScrollbar", troughcolor=trough, background=trough,
                         bordercolor=trough, lightcolor=trough, darkcolor=trough)


class Section:
    """Rozbalovací část formuláře: nadpis se šipkou, obsah je vidět jen po rozbalení."""

    def __init__(self, theme, master, title, on_open):
        self.theme, self.on_open = theme, on_open
        self.actions = []  # tlačítka vpravo v nadpisu, vidět jen po rozbalení
        self.frame = ttk.Frame(master)
        self.frame.columnconfigure(0, weight=1)
        self.head = ttk.Frame(self.frame)
        self.head.grid(row=0, column=0, sticky="ew")
        self.button = ttk.Button(self.head, text=title, style="Section.TButton", compound="left",
                                 command=lambda: self.show(not self.open))
        self.button.pack(side="left")
        px = theme.px
        self.body = ttk.Frame(self.frame, padding=(px(4), px(2), 0, px(10)))
        self.body.grid(row=1, column=0, sticky="ew")
        self.body.columnconfigure(0, weight=1)
        self.show(False)

    def show(self, is_open):
        self.open = is_open
        self.button.configure(image=self.theme.chevron[is_open])
        if is_open:
            self.body.grid()
            for w in self.actions:
                w.pack(side="right")
            self.on_open()
        else:
            self.body.grid_remove()
            for w in self.actions:
                w.pack_forget()


class Field:
    """Jeden přepínač spa2md.py ve formuláři; druh prvku určuje argparse akce."""

    def __init__(self, action):
        self.action = action
        self.opt = action.option_strings[0]
        self.widgets = []   # prvky, které se zašedí, když přepínač nemá účinek
        self.text = None    # tk.Text u opakovatelného přepínače (jedna hodnota na řádek)
        if action.nargs == 0:
            self.kind, self.var = "flag", tk.BooleanVar()
        else:
            self.kind = "list" if isinstance(action.default, list) else "value"
            self.var = tk.StringVar()
        self.reset()

    def reset(self):
        d = self.action.default
        self.set(bool(d) if self.kind == "flag" else d if isinstance(d, list) else "" if d is None else str(d))

    def set(self, value):
        if self.kind == "flag":
            self.var.set(bool(value))
            return
        if isinstance(value, list):
            value = "\n".join(map(str, value))
        value = str(value)
        self.var.set(value)
        if self.text is not None and self.text.get("1.0", "end-1c") != value:
            self.text.delete("1.0", "end")
            self.text.insert("1.0", value)

    def args(self, strict):
        """Argumenty pro spa2md.py, výchozí hodnoty vynechá. strict: neplatné číslo -> ValueError."""
        if self.kind == "flag":
            return [self.opt] if self.var.get() else []
        if self.kind == "list":
            values = [v.strip() for v in self.var.get().splitlines() if v.strip()]
        else:
            v = self.var.get().strip()
            if self.action.type is float:
                v = v.replace(",", ".")  # desetinná čárka
            values = [v] if v and not self._is_default(v, strict) else []
        # hodnotu začínající "-" by argparse považoval za další přepínač
        return [x for v in values for x in ([f"{self.opt}={v}"] if v.startswith("-") else [self.opt, v])]

    def _is_default(self, v, strict):
        t = self.action.type
        try:
            return (t(v) if t else v) == self.action.default
        except ValueError:
            if strict:
                raise ValueError(f"{self.opt}: „{v}“ není platné číslo.") from None
            return False


class App:
    def __init__(self, root, parser):
        self.root, self.parser = root, parser
        self.actions = {a.dest: a for a in parser._actions}
        self.fields = {}
        self.tabs = {}      # dest -> záložka s přepínačem
        self.sections = {}
        self.proc = None
        self.stopping = False
        self.waiting = False  # spa2md čeká na Enter po přihlášení
        self.run_task = None
        self.phase = "idle"   # barva tečky u stavu: idle, run, wait, ok, error
        self.dot_shown = None
        self.chunks = queue.Queue()

        self.url = tk.StringVar()
        self.out = tk.StringVar(value=self.actions["out"].default)
        self.task = tk.StringVar(value="download")
        self.browser = tk.StringVar(value="own")
        self.cdp = tk.StringVar(value=DEFAULT_CDP)
        self.status = tk.StringVar(value="Vyplň adresu první stránky a klikni na Spustit.")
        self.top_vars = {"url": self.url, "out": self.out, "task": self.task,
                         "browser": self.browser, "cdp": self.cdp}
        inspect = self.actions["inspect"].help
        self.hints = {
            "download": "Projde všechny stránky v rozsahu a uloží je jako Markdown s obrázky.",
            "inspect": inspect[:1].upper() + inspect[1:] + ". Návrh --selector z výpisu použiješ kliknutím.",
            "own": "Otevře se okno Chrome s uloženým profilem. Přihlásíš se v něm a klikneš na Pokračovat.",
            "cdp": "Nejspolehlivější pro přihlášení přes Google: otevři Chrome s ladicím portem, "
                   "přihlas se v něm a pak klikni na Spustit (--cdp).",
        }

        root.title("spa2md – webové učebnice do Markdownu")
        self.theme = Theme(root)
        px = self.theme.px
        root.minsize(px(860), px(600))
        icons = [img for img in (asset("logo.png"), asset("logo-48.png")) if img]
        if icons:
            root.iconphoto(True, *icons)
        self.logo = asset("logo-96.png" if self.theme.scale >= 1.75 else "logo-48.png")

        self._build()
        self.load_settings()
        for var in (*self.top_vars.values(), *(f.var for f in self.fields.values())):
            var.trace_add("write", self._changed)
        self._changed()
        self._set_running(False)
        root.update_idletasks()
        root.geometry(f"{min(px(1040), root.winfo_screenwidth() - px(60))}x"
                      f"{min(max(px(820), root.winfo_reqheight()), root.winfo_screenheight() - px(100))}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- rozvržení ----------

    def _build(self):
        root, t = self.root, self.theme
        px = t.px
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        self._build_header()

        form = ttk.Frame(root, padding=(px(28), px(22), px(28), 0))
        form.grid(row=1, column=0, sticky="ew")
        form.columnconfigure(0, weight=1)

        self.caption(form, "Adresa první stránky").grid(row=0, column=0, sticky="w")
        line = ttk.Frame(form)
        line.grid(row=1, column=0, sticky="ew")
        line.columnconfigure(0, weight=1)
        url = ttk.Entry(line, textvariable=self.url)
        url.grid(row=0, column=0, sticky="ew")
        url.bind("<Return>", lambda e: self.run())
        url.focus_set()
        self.run_btn = ttk.Button(line, width=9)
        self.run_btn.grid(row=0, column=1, padx=(px(8), 0))

        opts = ttk.Frame(form)
        opts.grid(row=2, column=0, sticky="ew", pady=(px(18), 0))
        opts.columnconfigure((0, 1, 2), weight=1, uniform="opts")

        col = self.column(opts, 0, "Uložit do")
        row = ttk.Frame(col)
        row.grid(sticky="ew")
        row.columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self.out, width=8).grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="Procházet…", command=lambda: self.pick_dir(self.out)).grid(
            row=0, column=1, padx=(px(6), 0))

        col = self.column(opts, 1, "Co udělat")
        self.segmented(col, self.task, (("download", "Stáhnout knihu"), ("inspect", "Jen prozkoumat"))).grid(
            sticky="ew")
        self.task_hint = self.hint(col)
        self.task_hint.grid(sticky="ew", padx=(px(3), 0), pady=(px(8), 0))

        col = self.column(opts, 2, "Prohlížeč")
        self.segmented(col, self.browser, (("own", "Vlastní okno"), ("cdp", "Běžící Chrome"))).grid(sticky="ew")
        self.cdp_row = ttk.Frame(col)
        self.cdp_row.grid(sticky="ew", pady=(px(6), 0))
        self.cdp_row.columnconfigure(0, weight=1)
        ttk.Entry(self.cdp_row, textvariable=self.cdp, width=8).grid(row=0, column=0, sticky="ew")
        ttk.Button(self.cdp_row, text="Otevřít Chrome", command=self.launch_chrome).grid(
            row=0, column=1, padx=(px(6), 0))
        self.browser_hint = self.hint(col)
        self.browser_hint.grid(sticky="ew", padx=(px(3), 0), pady=(px(8), 0))

        adv = self.sections["advanced"] = Section(t, form, "Pokročilé možnosti", self._fit_window)
        adv.frame.grid(row=3, column=0, sticky="ew", pady=(px(16), 0))
        self.badge = ttk.Label(adv.head, style="Badge.TLabel")
        adv.actions.append(ttk.Button(adv.head, text="Výchozí nastavení", style="Ghost.TButton",
                                      command=self.reset))
        nb = self.nb = ttk.Notebook(adv.body)
        nb.grid(row=0, column=0, sticky="ew")
        # argparse nemá veřejné API pro skupiny; _action_groups/_group_actions se nemění od Pythonu 3.2
        for group in self.parser._action_groups:
            actions = [a for a in group._group_actions if a.dest not in TOP]
            if not actions:
                continue
            title = group.title
            if title in ("positional arguments", "options", "optional arguments"):
                title = "Ostatní"
            tab = ttk.Frame(nb, padding=(px(4), px(12), 0, px(4)))
            tab.columnconfigure(2, weight=1)
            nb.add(tab, text=title)
            for row, action in enumerate(actions):
                self._add_field(tab, row, action)
                self.tabs[action.dest] = tab
        help_tab = ttk.Frame(nb, padding=(0, px(12), 0, 0))
        nb.add(help_tab, text="Nápověda")
        box = ttk.Frame(help_tab, style="Code.TFrame", padding=(px(14), px(10), px(6), px(10)))
        box.pack(fill="both", expand=True)
        help_text = self.scrolled_text(box, 0, CODE, "Code", height=8, width=20, wrap="word", font="TkFixedFont")
        help_text.insert("1.0", self.parser.format_help())
        help_text.configure(state="disabled")

        sec = self.sections["command"] = Section(t, form, "Příkaz pro terminál", self._fit_window)
        sec.frame.grid(row=4, column=0, sticky="ew")
        box = ttk.Frame(sec.body, style="Code.TFrame", padding=(px(14), px(10)))
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)
        self.cmd_text = tk.Text(box, height=1, width=10, wrap="char", font="TkFixedFont", state="disabled",
                                **text_style(CODE))
        self.cmd_text.grid(row=0, column=0, sticky="ew")
        self.cmd_text.bind("<Configure>", self._fit_cmd)
        ttk.Button(sec.body, text="Kopírovat", command=self.copy_cmd).grid(
            row=0, column=1, sticky="n", padx=(px(8), 0))

        card = ttk.Frame(root, style="Console.TFrame", padding=(px(18), px(10), px(10), px(12)))
        card.grid(row=2, column=0, sticky="nsew", padx=px(28), pady=(px(10), px(24)))
        head = ttk.Frame(card, style="Night.TFrame")
        head.grid(row=0, column=0, columnspan=2, sticky="ew")
        head.columnconfigure(1, weight=1)
        self.dot = ttk.Label(head, style="Night.TLabel")
        self.dot.grid(row=0, column=0, padx=(0, px(10)))
        self.hint(head, style="Night.TLabel", textvariable=self.status).grid(row=0, column=1, sticky="ew")
        self.cont_btn = ttk.Button(head, text="Pokračovat", style="Teal.TButton", command=self.send_enter)
        self.cont_btn.grid(row=0, column=2, padx=(px(10), 0))
        self.cont_btn.grid_remove()
        ttk.Button(head, text="Otevřít složku", style="Night.TButton", command=self.open_out).grid(
            row=0, column=3, padx=(px(4), 0))
        tk.Frame(card, height=1, background=NIGHT_LINE).grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(px(8), px(8)))
        log = self.log = self.scrolled_text(
            card, 2, INK, "Night", height=8, width=20, wrap="word", font="TkFixedFont", spacing1=px(1),
            **text_style(INK, fg=PERIWINKLE, select=INDIGO_PRESS, select_fg=WHITE))
        log.tag_configure("error", foreground="#FDA4AF")
        log.tag_configure("warn", foreground="#FCD34D")
        log.tag_configure("page", foreground="#A5B4FC")
        log.tag_configure("ok", foreground=MINT, font=t.mono_bold)
        log.tag_configure("prompt", foreground="#F9A8D4", font=t.mono_bold)
        log.tag_configure("cmd", foreground=SLATE)
        log.tag_configure("selector", foreground=MINT, underline=True)
        log.tag_bind("selector", "<Button-1>", self.use_selector)
        log.tag_bind("selector", "<Enter>", lambda e: log.configure(cursor="hand2"))
        log.tag_bind("selector", "<Leave>", lambda e: log.configure(cursor=""))
        log.insert("1.0", "Tady se objeví výpis spa2md.", "cmd")
        log.configure(state="disabled")
        log.mark_set("line", "1.0")
        log.mark_gravity("line", "left")

    def _build_header(self):
        t, px = self.theme, self.theme.px
        h = px(84)
        c = self.header = tk.Canvas(self.root, height=h, width=1, highlightthickness=0, borderwidth=0,
                                    background=INK)
        c.grid(row=0, column=0, sticky="ew")
        x = px(28)
        if self.logo:
            c.create_image(x, h // 2, image=self.logo, anchor="w")
            x += self.logo.width() + px(16)
        th = t.headline.metrics("linespace")
        y = (h - th - t.subtitle.metrics("linespace")) // 2
        c.create_text(x, y + th, text="Webové učebnice a dokumentace do Markdownu", fill=LAVENDER,
                      font=t.subtitle, anchor="nw")
        for text, color in (("spa", WHITE), ("2", MINT), ("md", WHITE)):
            c.create_text(x, y, text=text, fill=color, font=t.headline, anchor="nw")
            x += t.headline.measure(text)
        c.bind("<Configure>", self._draw_header)

    def _draw_header(self, event):
        """Pozadí banneru: přechod indigo -> tmavě tyrkysová s jemnou mřížkou teček."""
        c, px = self.header, self.theme.px
        w, h = max(event.width, 1), event.height
        c.delete("bg")
        step = px(4)
        for x in range(0, w, step):
            c.create_rectangle(x, 0, x + step, h, width=0, fill=_mix(INK, INK_TEAL, x / w), tags="bg")
        gap, r = px(28), 1.6 * self.theme.scale
        for x in range(px(2), w, gap):
            dot = _mix(_mix(INK, INK_TEAL, x / w), WHITE, 0.07)
            for y in range(px(2), h, gap):
                c.create_oval(x - r, y - r, x + r, y + r, width=0, fill=dot, tags="bg")
        c.tag_lower("bg")

    def _fit_window(self):
        """Po rozbalení části zvětší okno, aby se výpis nezmáčkl; nejvýš na výšku obrazovky.
        Při startu (okno ještě není vidět) výšku nastaví __init__."""
        root = self.root
        if not root.winfo_ismapped():
            return
        root.update_idletasks()
        need = min(root.winfo_reqheight(), root.winfo_screenheight() - self.theme.px(100))
        if root.winfo_height() < need:
            root.geometry(f"{root.winfo_width()}x{need}")

    def caption(self, master, text):
        px = self.theme.px
        return ttk.Label(master, text=text, style="Caption.TLabel", padding=(px(3), 0, 0, px(6)))

    def column(self, master, index, title):
        col = ttk.Frame(master)
        col.grid(row=0, column=index, sticky="new", padx=(0 if index == 0 else self.theme.px(16), 0))
        col.columnconfigure(0, weight=1)
        self.caption(col, title).grid(sticky="w")
        return col

    def segmented(self, master, var, options):
        track = ttk.Frame(master, style="Seg.TFrame", padding=self.theme.px(3))
        for i, (value, text) in enumerate(options):
            ttk.Radiobutton(track, text=text, value=value, variable=var, style="Seg.TRadiobutton").grid(
                row=0, column=i, sticky="nsew")
            track.columnconfigure(i, weight=1, uniform="seg")
        return track

    def _add_field(self, tab, row, action):
        px = self.theme.px
        f = self.fields[action.dest] = Field(action)
        label = ttk.Label(tab, text=", ".join(action.option_strings), style="Option.TLabel")
        label.grid(row=row, column=0, sticky="nw", padx=(0, px(16)), pady=(px(10), 0))
        if f.kind == "flag":
            box = ttk.Checkbutton(tab, variable=f.var, style="Switch.TCheckbutton")
            inputs = [box]
        elif f.kind == "list":
            box = ttk.Frame(tab, style="Field.TFrame", padding=(px(14), px(9)))
            area = f.text = tk.Text(box, width=34, height=3, wrap="none", undo=True, font="TkFixedFont",
                                    **text_style(WHITE))
            area.pack(fill="both", expand=True)
            area.insert("1.0", f.var.get())
            area.edit_modified(False)
            area.bind("<<Modified>>", lambda e: self._text_changed(f))
            area.bind("<FocusIn>", lambda e: box.state(["focus"]), add="+")
            area.bind("<FocusOut>", lambda e: box.state(["!focus"]), add="+")
            inputs = [box, area]
        elif action.type in (int, float):
            box = ttk.Spinbox(tab, textvariable=f.var, width=8, from_=0, to=10 ** 6,
                              increment=1 if action.type is int else 0.5)
            inputs = [box]
        else:
            box = ttk.Frame(tab)
            entry = ttk.Entry(box, textvariable=f.var, width=30)
            entry.pack(side="left")
            inputs = [entry]
            if action.dest in FOLDERS:
                pick = ttk.Button(box, text="Procházet…", command=lambda: self.pick_dir(f.var))
                pick.pack(side="left", padx=(px(6), 0))
                inputs.append(pick)
        box.grid(row=row, column=1, sticky="nw", pady=(px(2), px(2)))
        text = action.help or ""
        if f.kind == "list":
            text += " (každý na vlastní řádek)"
        hint = self.hint(tab, text)
        hint.grid(row=row, column=2, sticky="new", padx=(px(16), 0), pady=(px(10), 0))
        f.widgets = [label, *inputs, hint]

    def hint(self, master, text="", style="Hint.TLabel", **kw):
        """Popisek zalomený na šířku, kterou mu dá mřížka; sám okno nerozšiřuje (width=1)."""
        lbl = ttk.Label(master, text=text, style=style, width=1, justify="left", **kw)
        lbl.bind("<Configure>", lambda e: lbl.configure(wraplength=max(e.width, 120)))
        return lbl

    def scrolled_text(self, master, row, bg, scroll_style, **opts):
        """tk.Text s posuvníkem, který je vidět, jen když se text nevejde."""
        px = self.theme.px
        text = tk.Text(master, **{**text_style(bg), **opts})
        bar = ttk.Scrollbar(master, command=text.yview, style=scroll_style + ".Vertical.TScrollbar")

        def scrolled(first, last):
            bar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                bar.grid_remove()
            else:
                bar.grid()
        text.configure(yscrollcommand=scrolled)
        text.grid(row=row, column=0, sticky="nsew")
        bar.grid(row=row, column=1, sticky="ns", padx=(px(6), 0))
        bar.grid_remove()
        # sloupec drží místo i pro skrytý posuvník, jinak by se text při jeho zobrazení přezalomil
        master.columnconfigure(1, minsize=px(16))
        master.columnconfigure(0, weight=1)
        master.rowconfigure(row, weight=1)
        return text

    # ---------- formulář -> příkaz ----------

    def build_args(self, strict):
        """Argumenty spa2md.py podle formuláře. strict: chybějící/neplatné údaje -> ValueError."""
        url = self.url.get().strip()
        if strict and not url:
            raise ValueError("Vyplň adresu první stránky.")
        args = [url or "<adresa>"]
        out = self.out.get().strip()
        if out and out != self.actions["out"].default:
            args += ["-o", out]
        if self.task.get() == "inspect":
            args.append("--inspect")
        own = self.browser.get() == "own"
        if not own:
            cdp = self.cdp.get().strip()
            if strict and not cdp:
                raise ValueError(f"Vyplň adresu běžícího Chrome, např. {DEFAULT_CDP}")
            args += ["--cdp", cdp or DEFAULT_CDP]
        for dest, f in self.fields.items():
            if own or dest not in OWN_BROWSER_ONLY:
                args += f.args(strict)
        return args

    @staticmethod
    def command_line(args):
        return "python spa2md.py " + " ".join(quote(a) for a in args)

    def _changed(self, *_):
        own = self.browser.get() == "own"
        for dest in OWN_BROWSER_ONLY & self.fields.keys():
            for w in self.fields[dest].widgets:
                set_enabled(w, own)
        if own:
            self.cdp_row.grid_remove()
        else:
            self.cdp_row.grid()
        self.task_hint.configure(text=self.hints.get(self.task.get(), ""))
        self.browser_hint.configure(text=self.hints.get(self.browser.get(), ""))
        # změněné přepínače jsou v zabalené části vidět jen na štítku u nadpisu
        n = sum(1 for d, f in self.fields.items() if (own or d not in OWN_BROWSER_ONLY) and f.args(strict=False))
        if n:
            self.badge.configure(text=changes(n))
            self.badge.pack(side="left", padx=(self.theme.px(6), 0))
        else:
            self.badge.pack_forget()
        self.cmd_text.configure(state="normal")
        self.cmd_text.delete("1.0", "end")
        self.cmd_text.insert("1.0", self.command_line(self.build_args(strict=False)))
        self.cmd_text.configure(state="disabled")
        self._fit_cmd()

    def _fit_cmd(self, *_):
        """Výška náhledu příkazu podle počtu zalomených řádků, aby byl vidět celý."""
        n = self.cmd_text.count("1.0", "end-1c", "displaylines")
        n = (n[0] if isinstance(n, tuple) else n or 0) + 1
        if int(self.cmd_text.cget("height")) != min(n, 6):
            self.cmd_text.configure(height=min(n, 6))

    def _text_changed(self, f):
        if f.text.edit_modified():
            f.var.set(f.text.get("1.0", "end-1c"))
            f.text.edit_modified(False)

    def copy_cmd(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.command_line(self.build_args(strict=False)))
        self.set_status("Příkaz je ve schránce.")

    def reset(self):
        """Výchozí hodnoty všech přepínačů; adresa zůstane."""
        self.out.set(self.actions["out"].default)
        self.task.set("download")
        self.browser.set("own")
        self.cdp.set(DEFAULT_CDP)
        for f in self.fields.values():
            f.reset()

    def pick_dir(self, var):
        cur = os.path.join(HERE, var.get().strip())
        path = filedialog.askdirectory(parent=self.root, mustexist=False,
                                       initialdir=cur if os.path.isdir(cur) else HERE)
        if not path:
            return
        try:
            rel = os.path.relpath(path, HERE)
        except ValueError:  # Windows: jiný disk
            rel = os.pardir
        var.set(path if rel == os.pardir or rel.startswith(os.pardir + os.sep) else rel)

    # ---------- stav ----------

    def set_status(self, text, phase=None):
        self.status.set(text)
        if phase:
            self.phase = phase
            self._dot()

    def _dot(self):
        """Tečka u stavu; během běhu pulzuje mezi tyrkysovou a mátovou."""
        name = self.phase
        if name == "run" and int(time.monotonic() * 1.6) % 2:
            name = "run2"
        if name != self.dot_shown:
            self.dot.configure(image=self.theme.dots[name])
            self.dot_shown = name

    def _show_continue(self, on):
        self.waiting = on
        if on:
            self.cont_btn.grid()
        else:
            self.cont_btn.grid_remove()

    # ---------- spuštění ----------

    def run(self):
        if self.proc:
            return
        try:
            args = self.build_args(strict=True)
        except ValueError as e:
            messagebox.showerror("spa2md", str(e), parent=self.root)
            return
        self.save_settings()
        try:
            self.proc = subprocess.Popen(
                [child_python(), "-u", SCRIPT, *args], cwd=HERE,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **detached())
        except OSError as e:
            messagebox.showerror("spa2md", f"spa2md.py nejde spustit: {e}", parent=self.root)
            return
        self.stopping = False
        self.run_task = self.task.get()
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.mark_set("line", "1.0")
        self.write_log("$ " + self.command_line(args) + "\n\n", "cmd")
        threading.Thread(target=self._read, args=(self.proc.stdout,), daemon=True).start()
        self._set_running(True)
        self.set_status("Běží…", "run")
        self.root.after(50, self._poll)

    def _read(self, stream):
        """Čte po kouscích, ne po řádcích: výzva k přihlášení (input) nekončí novým řádkem."""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while data := stream.read1(65536):
            self.chunks.put(decoder.decode(data))
        self.chunks.put(decoder.decode(b"", final=True))
        self.chunks.put(None)

    def _poll(self):
        parts, done = [], False
        while True:
            try:
                chunk = self.chunks.get_nowait()
            except queue.Empty:
                break
            if chunk is None:
                done = True
                break
            parts.append(chunk)
        if parts:
            self.write_log("".join(parts))
        if done:
            self._finished()
        else:
            self._dot()
            self.root.after(50, self._poll)

    def write_log(self, text, tag=None):
        log = self.log
        follow = log.yview()[1] >= 0.999
        log.configure(state="normal")
        for part in text.splitlines(keepends=True):
            log.insert("end", part)
            if not part.endswith("\n"):
                continue
            line = log.get("line", "end-1c")
            t = tag or line_tag(line)
            if t:
                log.tag_add(t, "line", "end-1c")
            m = PAGE_RE.match(line)
            if m:
                self.set_status(f"Stránka {m[1]}: {m[2]}")
            log.mark_set("line", "end-1c")
        pending = log.get("line", "end-1c")
        if pending.lstrip().startswith(">>>"):
            log.tag_add("prompt", "line", "end-1c")
            if self.proc and not self.waiting:
                self._show_continue(True)
                self.set_status("Přihlas se v otevřeném okně Chrome a otevři učebnici. "
                                "Pak klikni na Pokračovat.", "wait")
        log.configure(state="disabled")
        if follow:
            log.see("end")

    def send_enter(self):
        self._show_continue(False)
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(b"\n")
            self.proc.stdin.flush()
        except OSError:
            return
        self.write_log("\n")
        self.set_status("Běží…", "run")

    def stop(self):
        p = self.proc
        if not p or p.poll() is not None:
            return
        self.stopping = True
        set_enabled(self.run_btn, False)
        self._show_continue(False)
        self.set_status("Zastavuji…", "run")
        terminate(p)
        self.root.after(5000, lambda: terminate(p, force=True))

    def _finished(self):
        code = self.proc.wait()
        self.proc = None
        self._set_running(False)
        if self.stopping:
            self.set_status("Zastaveno.", "idle")
        elif code:
            self.set_status(f"Skončilo chybou (kód {code}), podrobnosti jsou ve výpisu.", "error")
        elif self.run_task == "inspect":
            self.set_status("Průzkum hotový. Kliknutím na podtržený --selector ho použiješ pro stahování.", "ok")
        else:
            self.set_status("Dokončeno.", "ok")

    def _set_running(self, running):
        """Hlavní tlačítko je Spustit, za běhu Zastavit."""
        self.run_btn.configure(text="Zastavit" if running else "Spustit",
                               style="Danger.TButton" if running else "Accent.TButton",
                               command=self.stop if running else self.run)
        set_enabled(self.run_btn, True)
        self._show_continue(False)
        self._dot()

    def use_selector(self, event):
        at = f"@{event.x},{event.y}"
        m = SELECTOR_RE.match(self.log.get(f"{at} linestart", f"{at} lineend"))
        if not m or "selector" not in self.fields:
            return
        self.fields["selector"].set(m[1])
        self.task.set("download")
        self.sections["advanced"].show(True)
        self.nb.select(self.tabs["selector"])
        self.set_status(f'Nastaveno --selector "{m[1]}". Akce přepnuta na Stáhnout knihu.')

    def open_out(self):
        path = os.path.join(HERE, self.out.get().strip() or self.actions["out"].default)
        if not os.path.isdir(path):
            messagebox.showinfo("spa2md", f"Složka {path} zatím neexistuje.", parent=self.root)
            return
        try:
            if os.name == "nt":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
        except OSError as e:
            messagebox.showerror("spa2md", f"Složku nejde otevřít: {e}", parent=self.root)

    def launch_chrome(self):
        cdp = self.cdp.get().strip() or DEFAULT_CDP
        try:
            port = urlparse(cdp).port or 9222
        except ValueError:
            port = 9222
        self.cdp.set(cdp)
        self.browser.set("cdp")
        args = [f"--remote-debugging-port={port}",
                "--user-data-dir=" + os.path.join(os.path.expanduser("~"), "chrome-debug")]
        if self.url.get().strip():
            args.append(self.url.get().strip())
        chrome = find_chrome()
        if not chrome:
            messagebox.showerror("spa2md", "Google Chrome jsem nenašel. Spusť ho ručně s těmito přepínači:\n\n"
                                 + " ".join(quote(a) for a in ["google-chrome", *args]), parent=self.root)
            return
        try:
            subprocess.Popen([chrome, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **detached())
        except OSError as e:
            messagebox.showerror("spa2md", f"Chrome nejde spustit: {e}", parent=self.root)
            return
        self.set_status(f"Chrome běží s ladicím portem {port}. Přihlas se v něm, otevři učebnici "
                        "a klikni na Spustit.")

    # ---------- nastavení a zavření ----------

    def save_settings(self):
        data = {k: v.get() for k, v in self.top_vars.items()}
        data["options"] = {d: f.var.get() for d, f in self.fields.items()}
        data["sections"] = {k: s.open for k, s in self.sections.items()}
        try:
            with open(SETTINGS, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
        except OSError:
            pass

    def load_settings(self):
        try:
            with open(SETTINGS, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for k, var in self.top_vars.items():
            if isinstance(data.get(k), str):
                var.set(data[k])
        opts = data.get("options")
        if isinstance(opts, dict):
            for dest, f in self.fields.items():
                if dest in opts:
                    f.set(opts[dest])
        sections = data.get("sections")
        if isinstance(sections, dict):
            for k, s in self.sections.items():
                if isinstance(sections.get(k), bool):
                    s.show(sections[k])

    def on_close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno("spa2md", "spa2md ještě běží. Zastavit ho a zavřít okno?",
                                       parent=self.root):
                return
            terminate(self.proc)
        self.save_settings()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        from spa2md import build_parser
    except ImportError as e:
        root.withdraw()
        messagebox.showerror("spa2md", f"Chybí knihovna {e.name}.\n\nNejdřív spusť ./install.sh "
                             "a okno pouštěj z prostředí .venv:\n\nsource .venv/bin/activate\n"
                             "python spa2md_gui.py")
        root.destroy()
        sys.exit(1)
    App(root, build_parser())
    root.mainloop()


if __name__ == "__main__":
    main()
