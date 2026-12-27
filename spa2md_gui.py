#!/usr/bin/env python3
"""
spa2md_gui.py - grafické rozhraní pro spa2md.py.

Formulář vzniká přímo z přepínačů spa2md.py (build_parser), takže ukazuje všechny
možnosti i s nápovědou a nový přepínač se v něm objeví sám. Tlačítko Spustit pustí
spa2md.py jako samostatný proces s argumenty z řádku „Příkaz“; jeho výpis běží v okně
a Enter po přihlášení nahrazuje tlačítko Pokračovat.

Spuštění:  python spa2md_gui.py
"""
import codecs
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading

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
        widget.configure(state="normal" if on else "disabled")
    else:
        widget.state(["!disabled"] if on else ["disabled"])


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
        self.proc = None
        self.stopping = False
        self.run_task = None
        self.chunks = queue.Queue()

        self.url = tk.StringVar()
        self.out = tk.StringVar(value=self.actions["out"].default)
        self.task = tk.StringVar(value="download")
        self.browser = tk.StringVar(value="own")
        self.cdp = tk.StringVar(value=DEFAULT_CDP)
        self.status = tk.StringVar(value="Vyplň adresu první stránky a klikni na Spustit.")
        self.top_vars = {"url": self.url, "out": self.out, "task": self.task,
                         "browser": self.browser, "cdp": self.cdp}

        root.title("spa2md – webové učebnice do Markdownu")
        root.minsize(860, 600)
        style = ttk.Style(root)
        if sys.platform.startswith("linux") and "clam" in style.theme_names():
            style.theme_use("clam")
        self.bold = tkfont.nametofont("TkDefaultFont").copy()
        self.bold.configure(weight="bold")
        self.mono_bold = tkfont.nametofont("TkFixedFont").copy()
        self.mono_bold.configure(weight="bold")
        style.configure("Hint.TLabel", foreground="#5f6368")
        style.configure("Accent.TButton", font=self.bold)

        self._build()
        self.load_settings()
        for var in (*self.top_vars.values(), *(f.var for f in self.fields.values())):
            var.trace_add("write", self._changed)
        self._changed()
        self._set_running(False)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- rozvržení ----------

    def _build(self):
        root = self.root
        root.columnconfigure(0, weight=1)

        top = ttk.Frame(root, padding=(10, 10, 10, 4))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Adresa první stránky:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        url = ttk.Entry(top, textvariable=self.url)
        url.grid(row=0, column=1, columnspan=2, sticky="ew", pady=2)
        url.bind("<Return>", lambda e: self.run())
        url.focus_set()
        ttk.Label(top, text="Výsledek do složky (-o):").grid(row=1, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(top, textvariable=self.out).grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Button(top, text="Procházet…", command=lambda: self.pick_dir(self.out)).grid(
            row=1, column=2, padx=(6, 0))

        modes = ttk.Frame(root, padding=(10, 4))
        modes.grid(row=1, column=0, sticky="ew")
        modes.columnconfigure((0, 1), weight=1, uniform="modes")

        task = ttk.LabelFrame(modes, text="Co udělat", padding=8)
        task.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        task.columnconfigure(0, weight=1)
        ttk.Radiobutton(task, text="Stáhnout knihu", value="download", variable=self.task).grid(sticky="w")
        self.hint(task, "projde všechny stránky v rozsahu a uloží je jako Markdown s obrázky").grid(
            sticky="ew", padx=(22, 0))
        ttk.Radiobutton(task, text="Prozkoumat první stránku (--inspect)", value="inspect",
                        variable=self.task).grid(sticky="w", pady=(6, 0))
        self.hint(task, self.actions["inspect"].help + "; návrh --selector z výpisu použiješ kliknutím").grid(
            sticky="ew", padx=(22, 0))

        br = ttk.LabelFrame(modes, text="Prohlížeč", padding=8)
        br.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        br.columnconfigure(1, weight=1)
        ttk.Radiobutton(br, text="Vlastní okno Chrome s uloženým profilem", value="own",
                        variable=self.browser).grid(row=0, column=0, columnspan=2, sticky="w")
        self.hint(br, "otevře se okno, přihlásíš se v něm a klikneš na Pokračovat").grid(
            row=1, column=0, columnspan=2, sticky="ew", padx=(22, 0))
        ttk.Radiobutton(br, text="Připojit k běžícímu Chrome (--cdp):", value="cdp",
                        variable=self.browser).grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.cdp_entry = ttk.Entry(br, textvariable=self.cdp, width=22)
        self.cdp_entry.grid(row=2, column=1, sticky="ew", padx=(4, 0), pady=(6, 0))
        ttk.Button(br, text="Spustit Chrome s ladicím portem", command=self.launch_chrome).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=(22, 0), pady=(4, 0))
        self.hint(br, "nejspolehlivější pro přihlášení přes Google: přihlas se v tomto Chromu "
                      "a pak klikni na Spustit").grid(row=4, column=0, columnspan=2, sticky="ew", padx=(22, 0))

        nb = ttk.Notebook(root)
        nb.grid(row=2, column=0, sticky="ew", padx=10, pady=(6, 0))
        # argparse nemá veřejné API pro skupiny; _action_groups/_group_actions se nemění od Pythonu 3.2
        for group in self.parser._action_groups:
            actions = [a for a in group._group_actions if a.dest not in TOP]
            if not actions:
                continue
            title = group.title
            if title in ("positional arguments", "options", "optional arguments"):
                title = "Ostatní"
            tab = ttk.Frame(nb, padding=10)
            tab.columnconfigure(2, weight=1)
            nb.add(tab, text=title)
            for row, action in enumerate(actions):
                self._add_field(tab, row, action)
        help_tab = ttk.Frame(nb, padding=4)
        nb.add(help_tab, text="Nápověda (--help)")
        self.scrolled_text(help_tab, self.parser.format_help(), height=6)

        cmd = ttk.Frame(root, padding=(10, 8, 10, 0))
        cmd.grid(row=3, column=0, sticky="ew")
        cmd.columnconfigure(1, weight=1)
        ttk.Label(cmd, text="Příkaz:").grid(row=0, column=0, sticky="nw", padx=(0, 8))
        self.cmd_text = tk.Text(cmd, height=2, wrap="char", font="TkFixedFont", state="disabled")
        self.cmd_text.grid(row=0, column=1, sticky="ew")
        self.cmd_text.bind("<Configure>", self._fit_cmd)
        ttk.Button(cmd, text="Kopírovat", command=self.copy_cmd).grid(row=0, column=2, sticky="n", padx=(6, 0))

        bar = ttk.Frame(root, padding=(10, 8))
        bar.grid(row=4, column=0, sticky="ew")
        self.run_btn = ttk.Button(bar, text="Spustit", style="Accent.TButton", command=self.run)
        self.cont_btn = ttk.Button(bar, text="Pokračovat (Enter)", command=self.send_enter)
        self.stop_btn = ttk.Button(bar, text="Zastavit", command=self.stop)
        for b in (self.run_btn, self.cont_btn, self.stop_btn):
            b.pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Výchozí nastavení", command=self.reset).pack(side="right")
        ttk.Button(bar, text="Otevřít složku s výsledkem", command=self.open_out).pack(side="right", padx=(0, 6))

        logf = ttk.Frame(root, padding=(10, 0))
        logf.grid(row=5, column=0, sticky="nsew")
        root.rowconfigure(5, weight=1)
        log = self.log = self.scrolled_text(logf, "", height=8)
        log.tag_configure("error", foreground="#c5221f")
        log.tag_configure("warn", foreground="#b06000")
        log.tag_configure("page", foreground="#1a73e8")
        log.tag_configure("ok", foreground="#188038", font=self.mono_bold)
        log.tag_configure("prompt", foreground="#8430ce", font=self.mono_bold)
        log.tag_configure("cmd", foreground="#5f6368")
        log.tag_configure("selector", foreground="#1a73e8", underline=True)
        log.tag_bind("selector", "<Button-1>", self.use_selector)
        log.tag_bind("selector", "<Enter>", lambda e: log.configure(cursor="hand2"))
        log.tag_bind("selector", "<Leave>", lambda e: log.configure(cursor=""))
        log.mark_set("line", "1.0")
        log.mark_gravity("line", "left")

        ttk.Label(root, textvariable=self.status, padding=(10, 4), anchor="w").grid(
            row=6, column=0, sticky="ew")

    def _add_field(self, tab, row, action):
        f = self.fields[action.dest] = Field(action)
        label = ttk.Label(tab, text=", ".join(action.option_strings))
        label.grid(row=row, column=0, sticky="nw", padx=(0, 12), pady=4)
        if f.kind == "flag":
            box = ttk.Checkbutton(tab, variable=f.var)
            inputs = [box]
        elif f.kind == "list":
            box = f.text = tk.Text(tab, width=34, height=3, wrap="none", undo=True)
            box.insert("1.0", f.var.get())
            box.edit_modified(False)
            box.bind("<<Modified>>", lambda e: self._text_changed(f))
            inputs = [box]
        elif action.type in (int, float):
            box = ttk.Spinbox(tab, textvariable=f.var, width=10, from_=0, to=10 ** 6,
                              increment=1 if action.type is int else 0.5)
            inputs = [box]
        else:
            box = ttk.Frame(tab)
            entry = ttk.Entry(box, textvariable=f.var, width=34)
            entry.pack(side="left")
            inputs = [entry]
            if action.dest in FOLDERS:
                pick = ttk.Button(box, text="…", width=3, command=lambda: self.pick_dir(f.var))
                pick.pack(side="left", padx=(4, 0))
                inputs.append(pick)
        box.grid(row=row, column=1, sticky="nw", pady=4)
        text = action.help or ""
        if f.kind == "list":
            text += " (každý na vlastní řádek)"
        hint = self.hint(tab, text)
        hint.grid(row=row, column=2, sticky="new", padx=(12, 0), pady=4)
        f.widgets = [label, *inputs, hint]

    def hint(self, master, text):
        lbl = ttk.Label(master, text=text, style="Hint.TLabel", wraplength=360, justify="left")
        lbl.bind("<Configure>", lambda e: lbl.configure(wraplength=max(e.width, 120)))
        return lbl

    def scrolled_text(self, master, content, height):
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        text = tk.Text(master, height=height, wrap="word", font="TkFixedFont")
        bar = ttk.Scrollbar(master, command=text.yview)
        text.configure(yscrollcommand=bar.set)
        text.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        text.insert("1.0", content)
        text.configure(state="disabled")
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
        set_enabled(self.cdp_entry, not own)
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
        self.status.set("Příkaz je ve schránce.")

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
        self.status.set("Běží…")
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
                self.status.set(f"Stránka {m[1]}: {m[2]}")
            log.mark_set("line", "end-1c")
        pending = log.get("line", "end-1c")
        if pending.lstrip().startswith(">>>"):
            log.tag_add("prompt", "line", "end-1c")
            if self.proc and self.cont_btn.instate(["disabled"]):
                set_enabled(self.cont_btn, True)
                self.status.set("Přihlas se v otevřeném okně Chrome a otevři učebnici. "
                                "Pak klikni na Pokračovat.")
        log.configure(state="disabled")
        if follow:
            log.see("end")

    def send_enter(self):
        set_enabled(self.cont_btn, False)
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(b"\n")
            self.proc.stdin.flush()
        except OSError:
            return
        self.write_log("\n")
        self.status.set("Běží…")

    def stop(self):
        p = self.proc
        if not p or p.poll() is not None:
            return
        self.stopping = True
        self.status.set("Zastavuji…")
        terminate(p)
        self.root.after(5000, lambda: terminate(p, force=True))

    def _finished(self):
        code = self.proc.wait()
        self.proc = None
        self._set_running(False)
        if self.stopping:
            self.status.set("Zastaveno.")
        elif code:
            self.status.set(f"Skončilo chybou (kód {code}), podrobnosti jsou ve výpisu.")
        elif self.run_task == "inspect":
            self.status.set("Průzkum hotový. Kliknutím na podtržený --selector ho použiješ pro stahování.")
        else:
            self.status.set("Dokončeno.")

    def _set_running(self, running):
        set_enabled(self.run_btn, not running)
        set_enabled(self.stop_btn, running)
        set_enabled(self.cont_btn, False)

    def use_selector(self, event):
        at = f"@{event.x},{event.y}"
        m = SELECTOR_RE.match(self.log.get(f"{at} linestart", f"{at} lineend"))
        if not m or "selector" not in self.fields:
            return
        self.fields["selector"].set(m[1])
        self.task.set("download")
        self.status.set(f'Nastaveno --selector "{m[1]}". Akce přepnuta na Stáhnout knihu.')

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
        self.status.set(f"Chrome běží s ladicím portem {port}. Přihlas se v něm, otevři učebnici "
                        "a klikni na Spustit.")

    # ---------- nastavení a zavření ----------

    def save_settings(self):
        data = {k: v.get() for k, v in self.top_vars.items()}
        data["options"] = {d: f.var.get() for d, f in self.fields.items()}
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
