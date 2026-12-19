#!/usr/bin/env python3
"""
Squeeze - make videos, music and photos smaller.

Just double-click this file. The first time it runs it downloads what it
needs by itself (about a minute, needs internet). After that it opens
instantly. Pick a file, pick a size, press the button.
"""
import os, sys, re, io, time, shutil, queue, tempfile, threading, subprocess
from pathlib import Path

APP = "Squeeze"
VIDEO = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v", ".mpg", ".mpeg", ".ts", ".3gp"}
AUDIO = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
NOWIN = 0x08000000 if os.name == "nt" else 0  # hide black console windows
FROZEN = getattr(sys, "frozen", False)
MB = 1024 * 1024


class Cancelled(Exception):
    pass


class Fail(Exception):
    pass


# ======================================================================
#  Engine
# ======================================================================
def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def clock(sec):
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def kind_of(path):
    e = Path(path).suffix.lower()
    return "video" if e in VIDEO else "audio" if e in AUDIO else "image" if e in IMAGE else None


def find_ffmpeg():
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    return shutil.which("ffmpeg")


def have_pillow():
    try:
        import PIL  # noqa
        return True
    except Exception:
        return False


def unique_out(src, ext):
    src = Path(src)
    base = str(src.with_name(src.stem + "_small"))
    p, n = Path(base + ext), 2
    while p.exists():
        p, n = Path(f"{base}_{n}{ext}"), n + 1
    return p


def probe(ff, path):
    r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                       errors="replace", creationflags=NOWIN)
    t = r.stderr
    d = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", t)
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else 0
    v = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", t)
    f = re.search(r"([\d.]+)\s*fps", t)
    fps = float(f.group(1)) if f else 30.0
    return {"dur": dur, "w": int(v.group(1)) if v else 0, "h": int(v.group(2)) if v else 0,
            "fps": min(fps if fps > 1 else 30.0, 30.0), "audio": "Audio:" in t, "has_video": bool(v)}


def plan_video(info, target, factor=0.95):
    """Work out bitrate and resolution that fit the target size."""
    dur, w, h, fps = info["dur"], info["w"], info["h"], info["fps"]
    budget = target * 8 * factor
    abr = 64_000 if info["audio"] else 0
    if abr and budget / dur < 160_000:
        abr = 32_000
    vbr = max(int(budget / dur - abr), 15_000)
    out_h = h
    for cand in (h, 1080, 720, 480, 360, 240, 144):
        if cand > h:
            continue
        if vbr / ((cand * w / h) * cand * fps) >= 0.08 or cand == 144:
            out_h = cand
            break
    return vbr, abr, out_h


def video_hint(info, target):
    if not info["dur"] or not info["h"]:
        return "", "mut"
    _, _, out_h = plan_video(info, target)
    if out_h == info["h"]:
        return "Looks great - your video keeps its original sharpness.", "good"
    if out_h >= 720:
        return f"Looks good - slightly reduced to {out_h}p.", "ok"
    if out_h >= 480:
        return f"Noticeably softer - reduced to {out_h}p. Pick a bigger size for better quality.", "warn"
    return f"Very small - the video will look blurry ({out_h}p). Pick a bigger size for better quality.", "bad"


def audio_kbps(dur, target):
    return max(8, min(int(target * 8 * 0.95 / dur / 1000), 320))


def audio_hint(info, target):
    if not info["dur"]:
        return "", "mut"
    k = audio_kbps(info["dur"], target)
    if k >= 128:
        return "Sounds great.", "good"
    if k >= 64:
        return "Sounds fine for talking and casual listening.", "ok"
    if k >= 32:
        return "Lower quality - fine for voice, weak for music.", "warn"
    return "Very low quality - bigger size recommended.", "bad"


def ffrun(cmd, dur, on_frac, cancel, holder):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace", creationflags=NOWIN)
    holder["proc"] = proc
    log = []
    try:
        for line in proc.stdout:
            if cancel.is_set():
                proc.kill()
                raise Cancelled()
            line = line.strip()
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    on_frac(min(max(int(line.split("=")[1]) / 1e6 / dur, 0), 1))
                except ValueError:
                    pass
            elif line and "=" not in line:
                log.append(line)
        rc = proc.wait()
    finally:
        holder["proc"] = None
    if cancel.is_set():
        raise Cancelled()
    if rc:
        raise Fail("The file couldn't be processed.\n" + "\n".join(log[-3:]))


def compress_video(ff, src, dst, target, cb, cancel, holder):
    info = probe(ff, src)
    if not info["has_video"] or not info["dur"]:
        raise Fail("Couldn't read this video. It may be damaged.")
    tmp = str(dst) + ".part"
    factor = 0.95
    try:
        for attempt in range(4):
            vbr, abr, out_h = plan_video(info, target, factor)
            vf = f"scale=-2:{out_h}" if out_h != info["h"] else "null"
            note = "" if attempt == 0 else "  (fine-tuning the size)"
            with tempfile.TemporaryDirectory() as td:
                log = os.path.join(td, "pass")
                base = [ff, "-y", "-v", "error", "-progress", "pipe:1", "-nostats", "-i", str(src),
                        "-vf", vf, "-r", f"{info['fps']:g}", "-c:v", "libx264", "-b:v", str(vbr),
                        "-preset", "medium", "-pix_fmt", "yuv420p", "-passlogfile", log]
                ffrun(base + ["-pass", "1", "-an", "-f", "null", os.devnull], info["dur"],
                      lambda f: cb(f * 0.35, "Step 1 of 2: analyzing..." + note), cancel, holder)
                audio = (["-c:a", "aac", "-b:a", str(abr), "-ac", "1" if abr < 48_000 else "2"]
                         if info["audio"] else ["-an"])
                ffrun(base + ["-pass", "2"] + audio + ["-f", "mp4", "-movflags", "+faststart", tmp],
                      info["dur"], lambda f: cb(0.35 + f * 0.65, "Step 2 of 2: compressing..." + note),
                      cancel, holder)
            size = os.path.getsize(tmp)
            if size <= target or attempt == 3:
                break
            factor *= (target / size) * 0.97
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def compress_audio(ff, src, dst, target, cb, cancel, holder):
    info = probe(ff, src)
    if not info["dur"]:
        raise Fail("Couldn't read this audio file.")
    k = audio_kbps(info["dur"], target)
    tmp = str(dst) + ".part"
    cmd = [ff, "-y", "-v", "error", "-progress", "pipe:1", "-nostats", "-i", str(src), "-vn",
           "-ac", "1" if k < 64 else "2"]
    if k < 64:
        cmd += ["-ar", "22050"]
    cmd += ["-c:a", "libmp3lame", "-b:a", f"{k}k", "-f", "mp3", tmp]
    try:
        ffrun(cmd, info["dur"], lambda f: cb(f, "Compressing..."), cancel, holder)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def compress_image(src, dst, target, cb, cancel):
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(src))
    if im.mode != "RGB":
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, "white")
        bg.paste(rgba, mask=rgba.split()[-1])
        im = bg
    factor, data, step = 1.0, b"", 0
    while True:
        cur = im if factor == 1 else im.resize((max(1, int(im.width * factor)), max(1, int(im.height * factor))), Image.LANCZOS)
        lo, hi, best = 5, 95, None
        while lo <= hi:
            if cancel.is_set():
                raise Cancelled()
            mid = (lo + hi) // 2
            buf = io.BytesIO()
            cur.save(buf, "JPEG", quality=mid, optimize=True)
            data = buf.getvalue()
            step += 1
            cb(min(step / 25, 0.95), "Compressing...")
            if len(data) <= target:
                best, lo = data, mid + 1
            else:
                hi = mid - 1
        if best is not None or factor < 0.05:
            break
        factor *= 0.8
    Path(dst).write_bytes(best if best is not None else data)


def compress(ff, kind, src, dst, target, cb, cancel, holder):
    if kind == "video":
        compress_video(ff, src, dst, target, cb, cancel, holder)
    elif kind == "audio":
        compress_audio(ff, src, dst, target, cb, cancel, holder)
    else:
        compress_image(src, dst, target, cb, cancel)
    cb(1.0, "Done")


# ======================================================================
#  Interface
# ======================================================================
def run_gui():
    import tkinter as tk
    from tkinter import filedialog

    try:  # crisp text on Windows
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    BG, CARD, CARD2 = "#0e1013", "#171a20", "#22262e"
    TXT, MUT, ACC, ACC_H = "#eceff4", "#8d95a3", "#6f8dff", "#8aa2ff"
    COLORS = {"good": "#4ade80", "ok": "#a3e635", "warn": "#fbbf24", "bad": "#f87171", "mut": MUT}
    FONT = "Segoe UI" if os.name == "nt" else "Helvetica"

    root = tk.Tk()
    root.title(APP)
    root.configure(bg=BG)
    root.minsize(580, 0)

    class Btn(tk.Label):
        def __init__(s, parent, text, cmd, primary=False, **kw):
            s.primary, s.cmd, s.enabled = primary, cmd, True
            super().__init__(parent, text=text, font=(FONT, 13 if primary else 11, "bold" if primary else "normal"),
                             padx=22, pady=13 if primary else 8, **kw)
            s._style(False)
            s.bind("<Enter>", lambda e: s._style(True))
            s.bind("<Leave>", lambda e: s._style(False))
            s.bind("<Button-1>", lambda e: s.cmd() if s.enabled else None)

        def _style(s, hover):
            if not s.enabled:
                s.config(bg=CARD2, fg="#5b6270", cursor="arrow")
            elif s.primary:
                s.config(bg=ACC_H if hover else ACC, fg="#0b0d12", cursor="hand2")
            else:
                s.config(bg="#2d323c" if hover else CARD2, fg=TXT, cursor="hand2")

        def set_enabled(s, v):
            s.enabled = v
            s._style(False)

    class Chip(tk.Label):
        def __init__(s, parent, text, value, var, on_change):
            super().__init__(parent, text=text, font=(FONT, 11), padx=14, pady=7, cursor="hand2")
            s.value, s.var, s.on_change = value, var, on_change
            s.bind("<Button-1>", s._click)
            s.paint()

        def _click(s, e):
            s.var.set(s.value)
            s.on_change()

        def paint(s):
            sel = s.var.get() == s.value
            s.config(bg=ACC if sel else CARD2, fg="#0b0d12" if sel else TXT,
                     font=(FONT, 11, "bold" if sel else "normal"))

    class Bar(tk.Canvas):
        def __init__(s, parent):
            super().__init__(parent, height=10, bg=CARD2, highlightthickness=0)
            s.f, s.pulsing = 0.0, False
            s.bind("<Configure>", lambda e: s.draw())

        def draw(s, left=0.0, width=None):
            s.delete("all")
            w = s.winfo_width()
            if s.pulsing:
                bw = w * 0.3
                x = left * (w - bw)
                s.create_rectangle(x, 0, x + bw, 10, fill=ACC, width=0)
            else:
                s.create_rectangle(0, 0, w * s.f, 10, fill=ACC, width=0)

        def set(s, f):
            s.pulsing, s.f = False, f
            s.draw()

    def card(parent):
        c = tk.Frame(parent, bg=CARD, padx=20, pady=16)
        c.pack(fill="x", pady=(0, 12))
        return c

    def heading(parent, n, text):
        r = tk.Frame(parent, bg=CARD)
        r.pack(fill="x", pady=(0, 10))
        tk.Label(r, text=str(n), bg=ACC, fg="#0b0d12", font=(FONT, 10, "bold"), width=2).pack(side="left")
        tk.Label(r, text=text, bg=CARD, fg=TXT, font=(FONT, 13, "bold")).pack(side="left", padx=10)

    # -------------------------------------------------------- first-run setup
    def need_setup():
        return find_ffmpeg() is None or not have_pillow()

    def setup_screen():
        wrap = tk.Frame(root, bg=BG, padx=30, pady=40)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text=APP, bg=BG, fg=TXT, font=(FONT, 28, "bold")).pack(anchor="w")
        title = tk.Label(wrap, text="Setting things up for the first time...", bg=BG, fg=TXT, font=(FONT, 13))
        title.pack(anchor="w", pady=(18, 4))
        sub = tk.Label(wrap, text="This takes about a minute and needs internet. It only happens once.",
                       bg=BG, fg=MUT, font=(FONT, 11), wraplength=500, justify="left")
        sub.pack(anchor="w", pady=(0, 18))
        bar = Bar(wrap)
        bar.pack(fill="x")
        bar.pulsing = True
        state = {"x": 0.0, "d": 0.03, "alive": True}
        q = queue.Queue()

        def anim():
            if not state["alive"]:
                return
            state["x"] += state["d"]
            if state["x"] >= 1 or state["x"] <= 0:
                state["d"] *= -1
            bar.draw(min(max(state["x"], 0), 1))
            root.after(30, anim)

        def work():
            pkgs = ["pillow", "imageio-ffmpeg"]
            base = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet"]
            r = subprocess.run(base + pkgs, capture_output=True, text=True, creationflags=NOWIN)
            if r.returncode:
                r = subprocess.run(base + ["--user"] + pkgs, capture_output=True, text=True, creationflags=NOWIN)
            q.put(r)

        def poll():
            try:
                r = q.get_nowait()
            except queue.Empty:
                root.after(300, poll)
                return
            state["alive"] = False
            if r.returncode == 0:
                subprocess.Popen([sys.executable, os.path.abspath(__file__), "--relaunched"] + sys.argv[1:2],
                                 creationflags=NOWIN)
                root.destroy()
            else:
                bar.pulsing = False
                bar.set(0)
                title.config(text="Setup didn't finish", fg=COLORS["bad"])
                sub.config(text="Check your internet connection and try again.\n\n" + (r.stderr or "")[-300:])
                Btn(wrap, "Try again", lambda: (wrap.destroy(), setup_screen()), primary=True).pack(anchor="w", pady=16)

        threading.Thread(target=work, daemon=True).start()
        anim()
        poll()

    if need_setup():
        if FROZEN or "--relaunched" in sys.argv:
            wrap = tk.Frame(root, bg=BG, padx=30, pady=40)
            wrap.pack()
            tk.Label(wrap, text="Something is missing", bg=BG, fg=COLORS["bad"], font=(FONT, 16, "bold")).pack(anchor="w")
            tk.Label(wrap, text="Squeeze couldn't find its video tools.\nTry reinstalling Python packages: pip install pillow imageio-ffmpeg",
                     bg=BG, fg=TXT, font=(FONT, 11), justify="left").pack(anchor="w", pady=10)
        else:
            setup_screen()
        root.mainloop()
        return

    ff = find_ffmpeg()

    # ------------------------------------------------------------- main UI
    S = {"path": None, "size": 0, "kind": None, "info": None, "busy": False, "out": None,
         "cancel": threading.Event(), "holder": {}}
    q = queue.Queue()
    choice = tk.StringVar(value="half")
    custom = tk.StringVar(value="20")

    page = tk.Frame(root, bg=BG, padx=26, pady=22)
    page.pack(fill="both", expand=True)
    tk.Label(page, text=APP, bg=BG, fg=TXT, font=(FONT, 28, "bold")).pack(anchor="w")
    tk.Label(page, text="Make videos, music and photos smaller. Your original is never changed.",
             bg=BG, fg=MUT, font=(FONT, 11)).pack(anchor="w", pady=(0, 16))

    # step 1
    c1 = card(page)
    heading(c1, 1, "Choose your file")
    pick_btn = Btn(c1, "Choose a file...", lambda: pick(), primary=False)
    pick_btn.pack(anchor="w")
    file_lbl = tk.Label(c1, text="Videos, music and photos are supported.", bg=CARD, fg=MUT,
                        font=(FONT, 11), justify="left", wraplength=500)
    file_lbl.pack(anchor="w", pady=(10, 0))

    # step 2
    c2 = card(page)
    heading(c2, 2, "How small should it be?")
    row1 = tk.Frame(c2, bg=CARD)
    row1.pack(anchor="w")
    chips = []
    for text, val in (("10 MB", "10"), ("25 MB", "25"), ("50 MB", "50"), ("100 MB", "100"),
                      ("Half size", "half"), ("Custom", "custom")):
        ch = Chip(row1, text, val, choice, lambda: changed())
        ch.pack(side="left", padx=(0, 6), pady=(0, 6))
        chips.append(ch)
    crow = tk.Frame(c2, bg=CARD)
    crow.pack(anchor="w", pady=(4, 0))
    tk.Label(crow, text="Custom size:", bg=CARD, fg=MUT, font=(FONT, 11)).pack(side="left")
    entry = tk.Entry(crow, textvariable=custom, width=7, bg=CARD2, fg=TXT, insertbackground=TXT, relief="flat",
                     font=(FONT, 12), justify="center", highlightthickness=1, highlightbackground=CARD2,
                     highlightcolor=ACC,
                     disabledbackground=CARD2, disabledforeground="#5b6270")
    entry.pack(side="left", padx=8, ipady=4)
    tk.Label(crow, text="MB", bg=CARD, fg=MUT, font=(FONT, 11)).pack(side="left")
    hint_lbl = tk.Label(c2, text="", bg=CARD, fg=MUT, font=(FONT, 11), justify="left", wraplength=500)
    hint_lbl.pack(anchor="w", pady=(12, 0))

    # step 3
    c3 = card(page)
    heading(c3, 3, "Make it smaller")
    go_btn = Btn(c3, "Make it smaller", lambda: start(), primary=True)
    go_btn.pack(fill="x")
    bar = Bar(c3)
    status_lbl = tk.Label(c3, text="", bg=CARD, fg=TXT, font=(FONT, 11), justify="left", wraplength=500)
    cancel_btn = Btn(c3, "Cancel", lambda: cancel())
    result_row = tk.Frame(c3, bg=CARD)
    Btn(result_row, "Show in folder", lambda: reveal(S["out"])).pack(side="left", padx=(0, 8))
    Btn(result_row, "Open", lambda: openfile(S["out"])).pack(side="left")

    # ---------------------------------------------------------- helpers
    def reveal(p):
        try:
            if os.name == "nt":
                subprocess.Popen(f'explorer /select,"{p}"')
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(Path(p).parent)])
        except Exception:
            pass

    def openfile(p):
        try:
            if os.name == "nt":
                os.startfile(str(p))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except Exception:
            pass

    def get_target():
        c = choice.get()
        try:
            if c == "half":
                return S["size"] // 2 if S["size"] else None
            v = float(custom.get().replace(",", ".")) if c == "custom" else float(c)
            return int(v * MB) if v > 0 else None
        except ValueError:
            return None

    def show_status(text, color="mut"):
        status_lbl.config(text=text, fg=COLORS.get(color, color))

    def changed():
        for ch in chips:
            ch.paint()
        entry.config(state="normal" if choice.get() == "custom" else "disabled")
        refresh()

    def refresh():
        S["ok"] = False
        if S["busy"]:
            return
        go_btn.set_enabled(False)
        if not S["path"]:
            hint_lbl.config(text="")
            return
        t = get_target()
        if t is None:
            hint_lbl.config(text="Type a size in MB, for example 20.", fg=COLORS["warn"])
            return
        if t >= S["size"]:
            hint_lbl.config(text=f"Your file is already {human(S['size'])}. Pick a smaller size.", fg=COLORS["warn"])
            return
        if S["kind"] == "video":
            text, col = video_hint(S["info"], t)
        elif S["kind"] == "audio":
            text, col = audio_hint(S["info"], t)
        else:
            text, col = "Quality is adjusted automatically. Photos are saved as .jpg.", "mut"
        hint_lbl.config(text=f"Result: about {human(t)}.  {text}", fg=COLORS[col])
        go_btn.set_enabled(True)

    def set_file(p):
        p = Path(p)
        k = kind_of(p)
        result_row.pack_forget()
        status_lbl.pack_forget()
        bar.pack_forget()
        if not p.is_file():
            return
        if k is None:
            file_lbl.config(text="That file type can't be made smaller here.\nSqueeze works with videos, music and photos.", fg=COLORS["bad"])
            S["path"] = None
            refresh()
            return
        S.update(path=p, size=p.stat().st_size, kind=k, info=None)
        extra = ""
        if k in ("video", "audio"):
            try:
                S["info"] = probe(ff, p)
                if S["info"]["dur"]:
                    extra = f"  -  {clock(S['info']['dur'])}"
            except Exception:
                S["info"] = {"dur": 0, "w": 0, "h": 0, "fps": 30, "audio": True, "has_video": False}
        file_lbl.config(text=f"{p.name}\n{k.capitalize()}  -  {human(S['size'])}{extra}", fg=TXT)
        refresh()

    def pick():
        if S["busy"]:
            return
        p = filedialog.askopenfilename(title="Choose a file to make smaller", filetypes=[
            ("Videos, music and photos", " ".join("*" + e for e in sorted(VIDEO | AUDIO | IMAGE))),
            ("All files", "*.*")])
        if p:
            set_file(p)

    def set_busy(b):
        S["busy"] = b
        pick_btn.set_enabled(not b)
        go_btn.set_enabled(False if b else go_btn.enabled)
        if b:
            cancel_btn.pack(anchor="w", pady=(12, 0))
        else:
            cancel_btn.pack_forget()
            refresh()

    def start():
        t = get_target()
        if S["busy"] or not S["path"] or t is None or t >= S["size"]:
            return
        ext = {"video": ".mp4", "audio": ".mp3", "image": ".jpg"}[S["kind"]]
        S["out"] = unique_out(S["path"], ext)
        S["cancel"] = threading.Event()
        S["holder"] = {}
        result_row.pack_forget()
        bar.pack(fill="x", pady=(14, 8))
        status_lbl.pack(anchor="w")
        bar.set(0)
        show_status("Starting...")
        set_busy(True)
        src, dst, kind, cancel_ev, holder = S["path"], S["out"], S["kind"], S["cancel"], S["holder"]

        def work():
            try:
                compress(ff, kind, src, dst, t, lambda f, m: q.put(("p", f, m)), cancel_ev, holder)
                q.put(("done", t))
            except Cancelled:
                q.put(("cancel",))
            except Fail as e:
                q.put(("err", str(e)))
            except Exception as e:
                q.put(("err", f"Something went wrong: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def cancel():
        S["cancel"].set()
        p = S["holder"].get("proc")
        if p:
            try:
                p.kill()
            except Exception:
                pass
        show_status("Cancelling...")

    def poll():
        try:
            while True:
                m = q.get_nowait()
                if m[0] == "p":
                    bar.set(m[1])
                    show_status(f"{m[2]}   {int(m[1] * 100)}%")
                elif m[0] == "done":
                    set_busy(False)
                    bar.set(1)
                    out_size = S["out"].stat().st_size
                    msg = f"Done!  {human(S['size'])}  ->  {human(out_size)}\nSaved as {S['out'].name}"
                    col = "good"
                    if out_size > m[1] * 1.03:
                        msg += f"\nCouldn't quite reach {human(m[1])}. Try a slightly bigger size."
                        col = "warn"
                    show_status(msg, col)
                    result_row.pack(anchor="w", pady=(12, 0))
                elif m[0] == "cancel":
                    set_busy(False)
                    bar.set(0)
                    show_status("Cancelled. Nothing was saved.")
                elif m[0] == "err":
                    set_busy(False)
                    bar.set(0)
                    show_status(m[1], "bad")
        except queue.Empty:
            pass
        root.after(100, poll)

    def on_close():
        S["cancel"].set()
        p = S["holder"].get("proc")
        if p:
            try:
                p.kill()
            except Exception:
                pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    changed()
    poll()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args and os.path.isfile(args[0]):  # file dragged onto the app icon
        set_file(args[0])
    root.mainloop()


if __name__ == "__main__":
    run_gui()
