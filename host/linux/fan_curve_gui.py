#!/usr/bin/env python3
"""GPU Fan Curve — drag points on a graph or edit a table; Apply writes curve.json."""
import json
import os
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
CURVE_JSON = os.path.join(HERE, "curve.json")
PRESET_DIR = os.path.join(HERE, "presets")
HOST_LOG = os.path.join(HERE, "host.log")
D_MIN, D_MAX, T_HARD = 15, 100, 85
T_LO, T_HI = 20, 95
DEFAULT_POINTS = [(40, 15), (85, 100)]

# Graph margins / size
PAD_L, PAD_R, PAD_T, PAD_B = 50, 20, 20, 40
W, H = 640, 360


def clamp_points(pts, mode="smooth"):
    cleaned = []
    for t, d in pts:
        t = int(round(t))
        d = int(round(d))
        d = max(D_MIN, min(D_MAX, d))
        if t >= T_HARD:
            d = D_MAX
        if T_LO - 5 <= t <= T_HI + 5:
            cleaned.append([t, d])
    if not cleaned:
        cleaned = [list(p) for p in DEFAULT_POINTS]
    cleaned.sort(key=lambda x: x[0])
    uniq = {}
    for t, d in cleaned:
        uniq[t] = d
    cleaned = [[t, uniq[t]] for t in sorted(uniq)]
    # ensure hard-limit point
    if not any(t >= T_HARD for t, _ in cleaned):
        cleaned.append([T_HARD, D_MAX])
        cleaned.sort(key=lambda x: x[0])
    else:
        cleaned = [[t, D_MAX if t >= T_HARD else d] for t, d in cleaned]
    if len(cleaned) > 10:
        # keep first 9 + hard limit
        hard = [T_HARD, D_MAX]
        cleaned = [p for p in cleaned if p[0] < T_HARD][:9] + [hard]
    return cleaned


def duty_at(pts, t, mode="smooth"):
    if t >= T_HARD:
        return D_MAX
    if not pts:
        return D_MAX
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        t0, d0 = pts[i - 1]
        t1, d1 = pts[i]
        if t <= t1:
            if mode == "step":
                # flat at previous duty until next point's temp
                return d0 if t < t1 else d1
            if t1 == t0:
                return d1
            return int(d0 + (t - t0) * (d1 - d0) / (t1 - t0) + 0.5)
    return pts[-1][1]


def points_to_ranges(pts, mode="smooth"):
    """Human-readable range rows for the table."""
    pts = clamp_points(pts, mode)
    rows = []
    if mode == "step":
        # each segment is flat at the left point's duty until the next point
        for i, (t, d) in enumerate(pts):
            if i == 0:
                rows.append(("up to %d°C" % t, d, t, d))
            else:
                prev_t = pts[i - 1][0]
                rows.append(("%d–%d°C" % (prev_t + 1, t), d, t, d))
    else:
        for i, (t, d) in enumerate(pts):
            if i == 0:
                rows.append(("≤ %d°C" % t, d, t, d))
            else:
                prev_t, prev_d = pts[i - 1]
                rows.append(("%d°C → %d%% (from %d°C/%d%%)" % (t, d, prev_t, prev_d), d, t, d))
    return rows


def parse_host_status():
    try:
        with open(HOST_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if " S " in l]
        if not lines:
            return None
        last = lines[-1]
        stamp = " ".join(last.split()[:2])
        kv = dict(p.split("=", 1) for p in last.split(" S ", 1)[1].split() if "=" in p)
        age = time.time() - time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
        return {
            "temp": None if kv.get("temp") in (None, "NA") else int(float(kv["temp"])),
            "duty": int(kv.get("duty", 0)),
            "rpm": int(kv.get("rpm", 0)),
            "failsafe": kv.get("failsafe") == "1",
            "age": age,
            "stamp": stamp,
        }
    except Exception:
        return None


class FanCurveApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("GPU Fan Curve")
        self.resizable(True, True)
        self.mode = tk.StringVar(value="smooth")
        self.points = [list(p) for p in DEFAULT_POINTS]
        self.drag_idx = None
        self._syncing = False
        self._build()
        self.load_curve_file(CURVE_JSON, quiet=True)
        self.after(500, self._tick_live)

    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.BOTH, expand=True)

        hdr = ttk.Frame(top)
        hdr.pack(fill=tk.X)
        ttk.Label(hdr, text="GPU Fan Curve", font=("Sans", 14, "bold")).pack(side=tk.LEFT)
        self.live_lbl = ttk.Label(hdr, text="Live: —", foreground="#333")
        self.live_lbl.pack(side=tk.RIGHT)

        mode_fr = ttk.Frame(top)
        mode_fr.pack(fill=tk.X, pady=(6, 2))
        ttk.Label(mode_fr, text="Mode:").pack(side=tk.LEFT)
        ttk.Radiobutton(mode_fr, text="Smooth (linear)", variable=self.mode,
                        value="smooth", command=self._on_mode).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(mode_fr, text="Step (flat ranges)", variable=self.mode,
                        value="step", command=self._on_mode).pack(side=tk.LEFT, padx=4)
        ttk.Label(mode_fr, text="  Min duty 15% · ≥85°C always 100%",
                  foreground="#666").pack(side=tk.LEFT, padx=12)

        self.canvas = tk.Canvas(top, width=W, height=H, bg="#1e1e1e",
                                highlightthickness=1, highlightbackground="#444")
        self.canvas.pack(fill=tk.BOTH, expand=False, pady=4)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._on_dbl)
        self.canvas.bind("<Button-3>", self._on_right)

        hint = ttk.Label(top, text="Drag points · Double-click empty area to add · Right-click a point to remove",
                         foreground="#555")
        hint.pack(anchor=tk.W)

        # Table
        tbl_fr = ttk.LabelFrame(top, text="Curve points (edit Temp °C / Fan %)", padding=4)
        tbl_fr.pack(fill=tk.BOTH, expand=True, pady=4)
        cols = ("idx", "temp", "duty", "desc")
        self.tree = ttk.Treeview(tbl_fr, columns=cols, show="headings", height=6)
        self.tree.heading("idx", text="#")
        self.tree.heading("temp", text="Temp °C")
        self.tree.heading("duty", text="Fan %")
        self.tree.heading("desc", text="Range")
        self.tree.column("idx", width=40, anchor=tk.CENTER)
        self.tree.column("temp", width=80, anchor=tk.CENTER)
        self.tree.column("duty", width=80, anchor=tk.CENTER)
        self.tree.column("desc", width=360, anchor=tk.W)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(tbl_fr, orient=tk.VERTICAL, command=self.tree.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", self._edit_cell)

        edit_fr = ttk.Frame(top)
        edit_fr.pack(fill=tk.X, pady=2)
        ttk.Label(edit_fr, text="Set selected → Temp:").pack(side=tk.LEFT)
        self.ent_t = ttk.Entry(edit_fr, width=6)
        self.ent_t.pack(side=tk.LEFT, padx=2)
        ttk.Label(edit_fr, text="Fan %:").pack(side=tk.LEFT)
        self.ent_d = ttk.Entry(edit_fr, width=6)
        self.ent_d.pack(side=tk.LEFT, padx=2)
        ttk.Button(edit_fr, text="Update point", command=self._apply_entry).pack(side=tk.LEFT, padx=4)
        ttk.Button(edit_fr, text="Add point", command=self._add_from_entry).pack(side=tk.LEFT)
        ttk.Button(edit_fr, text="Remove selected", command=self._remove_selected).pack(side=tk.LEFT, padx=4)

        # Quick step helpers
        step_fr = ttk.LabelFrame(top, text="Quick step builder (fills table as flat ranges)", padding=4)
        step_fr.pack(fill=tk.X, pady=4)
        ttk.Label(step_fr, text="Example: ≤40°C=15%, then 41–50=40%, 51–70=60%, ≥85=100%. "
                                "Switch to Step mode, edit points, Apply.").pack(anchor=tk.W)
        ttk.Button(step_fr, text="Load example step curve",
                   command=self._load_example_step).pack(anchor=tk.W, pady=2)

        btn = ttk.Frame(top)
        btn.pack(fill=tk.X, pady=6)
        ttk.Button(btn, text="Apply to fan", command=self.apply).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn, text="Reset to default", command=self.reset_default).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn, text="Save preset…", command=self.save_preset).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn, text="Load preset…", command=self.load_preset).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn, text="Reload from disk", command=lambda: self.load_curve_file(CURVE_JSON)).pack(side=tk.LEFT, padx=2)
        self.status = ttk.Label(btn, text="", foreground="#0a7")
        self.status.pack(side=tk.RIGHT)

        self._redraw()

    # --- coord transforms ---
    def _to_xy(self, t, d):
        cw = max(self.canvas.winfo_width(), W)
        ch = max(self.canvas.winfo_height(), H)
        x = PAD_L + (t - T_LO) / (T_HI - T_LO) * (cw - PAD_L - PAD_R)
        y = PAD_T + (1 - (d - 0) / 100.0) * (ch - PAD_T - PAD_B)
        return x, y

    def _from_xy(self, x, y):
        cw = max(self.canvas.winfo_width(), W)
        ch = max(self.canvas.winfo_height(), H)
        t = T_LO + (x - PAD_L) / max(1, (cw - PAD_L - PAD_R)) * (T_HI - T_LO)
        d = 100 * (1 - (y - PAD_T) / max(1, (ch - PAD_T - PAD_B)))
        t = max(T_LO, min(T_HI, int(round(t))))
        d = max(D_MIN, min(D_MAX, int(round(d))))
        if t >= T_HARD:
            d = D_MAX
        return t, d

    def _redraw(self):
        c = self.canvas
        c.delete("all")
        cw = max(c.winfo_width(), W)
        ch = max(c.winfo_height(), H)
        # grid
        for t in range(T_LO, T_HI + 1, 10):
            x, _ = self._to_xy(t, 0)
            c.create_line(x, PAD_T, x, ch - PAD_B, fill="#333")
            c.create_text(x, ch - PAD_B + 12, text="%d" % t, fill="#aaa", font=("Sans", 8))
        for d in range(0, 101, 20):
            _, y = self._to_xy(T_LO, d)
            c.create_line(PAD_L, y, cw - PAD_R, y, fill="#333")
            c.create_text(PAD_L - 18, y, text="%d" % d, fill="#aaa", font=("Sans", 8))
        # hard limit line
        xh, _ = self._to_xy(T_HARD, 0)
        c.create_line(xh, PAD_T, xh, ch - PAD_B, fill="#a33", dash=(4, 3))
        c.create_text(xh, PAD_T - 2, text="85°C=100%", fill="#c66", anchor=tk.N, font=("Sans", 8))
        # axes labels
        c.create_text(cw / 2, ch - 8, text="Temperature (°C)", fill="#ccc", font=("Sans", 9))
        c.create_text(12, ch / 2, text="Fan %", fill="#ccc", font=("Sans", 9), angle=90)

        pts = clamp_points(self.points, self.mode.get())
        self.points = pts
        mode = self.mode.get()

        # curve polyline (dense sample)
        poly = []
        for t in range(T_LO, T_HI + 1):
            d = duty_at(pts, t, mode)
            poly.extend(self._to_xy(t, d))
        if len(poly) >= 4:
            c.create_line(*poly, fill="#4af", width=2, smooth=False)

        # points
        for i, (t, d) in enumerate(pts):
            x, y = self._to_xy(t, d)
            r = 7
            color = "#f5c542" if t >= T_HARD else "#4af"
            c.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="#fff", width=2,
                          tags=("pt", "pt%d" % i))
            c.create_text(x, y - 14, text="%d°/%d%%" % (t, d), fill="#eee", font=("Sans", 8))

        # live marker
        st = getattr(self, "_live", None)
        if st and st.get("temp") is not None:
            t = st["temp"]
            d = st["duty"]
            x, y = self._to_xy(t, d)
            c.create_oval(x - 5, y - 5, x + 5, y + 5, outline="#0f0", width=2)
            c.create_line(x - 8, y, x + 8, y, fill="#0f0")
            c.create_line(x, y - 8, x, y + 8, fill="#0f0")

        self._refresh_table()

    def _refresh_table(self):
        self._syncing = True
        for i in self.tree.get_children():
            self.tree.delete(i)
        mode = self.mode.get()
        for i, (t, d) in enumerate(self.points):
            if mode == "step":
                if i == 0:
                    desc = "up to %d°C = %d%%" % (t, d)
                else:
                    desc = "%d–%d°C = %d%%" % (self.points[i - 1][0] + 1, t, d)
            else:
                desc = "point at %d°C → %d%%" % (t, d)
            self.tree.insert("", tk.END, iid=str(i), values=(i + 1, t, d, desc))
        self._syncing = False

    def _on_mode(self):
        self._redraw()

    def _nearest_pt(self, x, y, radius=12):
        best, bd = None, radius
        for i, (t, d) in enumerate(self.points):
            px, py = self._to_xy(t, d)
            dist = ((px - x) ** 2 + (py - y) ** 2) ** 0.5
            if dist <= bd:
                best, bd = i, dist
        return best

    def _on_press(self, ev):
        self.drag_idx = self._nearest_pt(ev.x, ev.y)

    def _on_drag(self, ev):
        if self.drag_idx is None:
            return
        t, d = self._from_xy(ev.x, ev.y)
        # first/last soft constraints: keep hard-limit point pinned at 85/100 if it's that point
        i = self.drag_idx
        if self.points[i][0] >= T_HARD:
            t, d = T_HARD, D_MAX
        self.points[i] = [t, d]
        self.points = clamp_points(self.points, self.mode.get())
        # re-find index after clamp (temp may have collided)
        # keep dragging the point closest to cursor
        self.drag_idx = self._nearest_pt(ev.x, ev.y, radius=999) or 0
        self._redraw()

    def _on_release(self, ev):
        self.drag_idx = None
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _on_dbl(self, ev):
        if self._nearest_pt(ev.x, ev.y) is not None:
            return
        if len(self.points) >= 10:
            messagebox.showwarning("Limit", "Maximum 10 curve points.")
            return
        t, d = self._from_xy(ev.x, ev.y)
        self.points.append([t, d])
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _on_right(self, ev):
        i = self._nearest_pt(ev.x, ev.y)
        if i is None:
            return
        if len(self.points) <= 2:
            messagebox.showinfo("Keep at least 2", "Need at least two points for a curve.")
            return
        # don't remove the hard-limit-only point without replacement
        del self.points[i]
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _edit_cell(self, ev):
        item = self.tree.focus()
        if not item:
            return
        i = int(item)
        t, d = self.points[i]
        self.ent_t.delete(0, tk.END); self.ent_t.insert(0, str(t))
        self.ent_d.delete(0, tk.END); self.ent_d.insert(0, str(d))

    def _apply_entry(self):
        item = self.tree.focus()
        if not item:
            messagebox.showinfo("Select", "Select a row in the table first.")
            return
        try:
            t = int(self.ent_t.get().strip())
            d = int(self.ent_d.get().strip())
        except ValueError:
            messagebox.showerror("Bad input", "Temp and Fan % must be integers.")
            return
        i = int(item)
        self.points[i] = [t, d]
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _add_from_entry(self):
        try:
            t = int(self.ent_t.get().strip())
            d = int(self.ent_d.get().strip())
        except ValueError:
            messagebox.showerror("Bad input", "Temp and Fan % must be integers.")
            return
        if len(self.points) >= 10:
            messagebox.showwarning("Limit", "Maximum 10 curve points.")
            return
        self.points.append([t, d])
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _remove_selected(self):
        item = self.tree.focus()
        if not item:
            return
        if len(self.points) <= 2:
            messagebox.showinfo("Keep at least 2", "Need at least two points.")
            return
        del self.points[int(item)]
        self.points = clamp_points(self.points, self.mode.get())
        self._redraw()

    def _load_example_step(self):
        # Example: <=40=15, 41-50=40, 51-70=60, then up to 85=100
        self.mode.set("step")
        self.points = [[40, 15], [50, 40], [70, 60], [85, 100]]
        self.points = clamp_points(self.points, "step")
        self._redraw()
        self.status.config(text="Loaded example step curve (not applied yet)")

    def reset_default(self):
        self.mode.set("smooth")
        self.points = [list(p) for p in DEFAULT_POINTS]
        self._redraw()
        self.status.config(text="Reset to default (not applied yet)")

    def apply(self):
        self.points = clamp_points(self.points, self.mode.get())
        # warn if any point below min (already clamped) or missing 85
        data = {
            "mode": self.mode.get(),
            "points": self.points,
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            tmp = CURVE_JSON + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.replace(tmp, CURVE_JSON)
        except Exception as e:
            messagebox.showerror("Write failed", str(e))
            return
        self._redraw()
        self.status.config(text="Applied → curve.json (host pushes to board within ~1s)")
        messagebox.showinfo(
            "Applied",
            "Saved curve.json.\n"
            "The fan host will push it to the ESP32 within about a second.\n"
            "Min duty is 15%%; at or above 85°C the fan is forced to 100%%.")

    def save_preset(self):
        os.makedirs(PRESET_DIR, exist_ok=True)
        path = filedialog.asksaveasfilename(
            initialdir=PRESET_DIR, defaultextension=".json",
            filetypes=[("JSON", "*.json")], title="Save preset")
        if not path:
            return
        data = {"mode": self.mode.get(), "points": self.points, "name": os.path.basename(path)}
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        self.status.config(text="Saved preset %s" % os.path.basename(path))

    def load_preset(self):
        path = filedialog.askopenfilename(
            initialdir=PRESET_DIR, filetypes=[("JSON", "*.json")], title="Load preset")
        if path:
            self.load_curve_file(path)

    def load_curve_file(self, path, quiet=False):
        try:
            with open(path) as f:
                data = json.load(f)
            self.mode.set(data.get("mode", "smooth"))
            self.points = clamp_points(data.get("points", DEFAULT_POINTS), self.mode.get())
            self._redraw()
            if not quiet:
                self.status.config(text="Loaded %s" % os.path.basename(path))
        except FileNotFoundError:
            if not quiet:
                messagebox.showwarning("Missing", "No curve file yet — using default.")
            self.points = [list(p) for p in DEFAULT_POINTS]
            self._redraw()
        except Exception as e:
            if not quiet:
                messagebox.showerror("Load failed", str(e))

    def _tick_live(self):
        st = parse_host_status()
        self._live = st
        if st is None:
            self.live_lbl.config(text="Live: no host.log data")
        else:
            fs = " FAILSAFE!" if st["failsafe"] else ""
            stale = " (stale %ds)" % int(st["age"]) if st["age"] > 15 else ""
            t = "NA" if st["temp"] is None else "%d°C" % st["temp"]
            self.live_lbl.config(
                text="Live: %s  %d%%  %d RPM%s%s" % (t, st["duty"], st["rpm"], fs, stale))
        self._redraw()
        self.after(1000, self._tick_live)


if __name__ == "__main__":
    app = FanCurveApp()
    app.mainloop()
