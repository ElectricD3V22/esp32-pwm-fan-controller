#!/usr/bin/env python3
"""Feed the GPU temperature to the ESP32 fan controller over USB serial.

Every second: read the V100 temp with nvidia-smi and send "T <n>\n".
On connect and whenever curve.json changes: send "C t1:d1,...\n".
If nvidia-smi fails, nothing is sent, so the board falls back to 100% fan
after 5 s. Reconnects if the board is unplugged. ESP32 status lines go to
host.log (rotating, capped at ~1 MB x 3).
"""
import json, logging, logging.handlers, os, subprocess, sys, time
import serial

PORT = os.environ.get("FAN_PORT", "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0")
BAUD = 115200
GPU_NAME = os.environ.get("FAN_GPU_NAME", "V100")
INTERVAL = 1.0
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "host.log")
CURVE_JSON = os.environ.get("FAN_CURVE_JSON", os.path.join(HERE, "curve.json"))
DEFAULT_POINTS = [[40, 15], [85, 100]]
D_MIN, D_MAX, T_HARD = 15, 100, 85

log = logging.getLogger("v100fan")
log.setLevel(logging.INFO)
fh = logging.handlers.RotatingFileHandler(LOG, maxBytes=1_000_000, backupCount=3)
fh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S %Z"))
log.addHandler(fh)
if sys.stdout.isatty() or os.environ.get("FAN_ECHO"):
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fh.formatter)
    log.addHandler(sh)


def read_temp():
    """Return GPU temperature (int °C) or None on any failure."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        rows = [r.rsplit(",", 1) for r in out.stdout.strip().splitlines() if "," in r]
        for name, t in rows:
            if GPU_NAME.lower() in name.lower():
                return int(t.strip())
        if len(rows) == 1:
            return int(rows[0][1].strip())
    except Exception:
        pass
    return None


def normalize_points(pts):
    """Validate/clamp points; always ensure 100% at >= T_HARD."""
    cleaned = []
    for p in pts:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        try:
            t = int(round(float(p[0])))
            d = int(round(float(p[1])))
        except (TypeError, ValueError):
            continue
        d = max(D_MIN, min(D_MAX, d))
        if t >= T_HARD:
            d = D_MAX
        cleaned.append([t, d])
    if not cleaned:
        cleaned = [list(p) for p in DEFAULT_POINTS]
    cleaned.sort(key=lambda x: x[0])
    # unique temps (keep last)
    uniq = {}
    for t, d in cleaned:
        uniq[t] = d
    cleaned = [[t, uniq[t]] for t in sorted(uniq)]
    # force hard limit point
    if not any(t >= T_HARD for t, _ in cleaned):
        cleaned.append([T_HARD, D_MAX])
        cleaned.sort(key=lambda x: x[0])
    else:
        cleaned = [[t, (D_MAX if t >= T_HARD else d)] for t, d in cleaned]
    if len(cleaned) > 10:
        cleaned = cleaned[:9] + [[T_HARD, D_MAX]]
    return cleaned


def load_curve_points():
    try:
        with open(CURVE_JSON, "r") as f:
            data = json.load(f)
        pts = data.get("points", data if isinstance(data, list) else DEFAULT_POINTS)
        return normalize_points(pts)
    except Exception as e:
        log.info("curve.json read failed (%s); using default", e)
        return [list(p) for p in DEFAULT_POINTS]


def curve_line(pts):
    body = ",".join("%d:%d" % (t, d) for t, d in pts)
    return ("C " + body + "\n").encode("ascii")


def open_port():
    s = serial.Serial()
    s.port = PORT
    s.baudrate = BAUD
    s.timeout = 0
    s.dtr = False
    s.rts = False
    s.open()
    return s


def main():
    ser = None
    rx = b""
    next_tick = time.monotonic()
    last_mtime = None
    last_sent_curve = None
    log.info("host start port=%s curve=%s", PORT, CURVE_JSON)
    while True:
        if ser is None:
            try:
                ser = open_port()
                rx = b""
                last_mtime = None  # force resend on reconnect
                last_sent_curve = None
                log.info("connected %s", PORT)
            except Exception as e:
                log.info("port unavailable (%s); retrying", e)
                time.sleep(2)
                continue
        try:
            # Push curve when file changes or on fresh connect
            try:
                mtime = os.path.getmtime(CURVE_JSON)
            except OSError:
                mtime = None
            if mtime != last_mtime or last_sent_curve is None:
                pts = load_curve_points()
                line = curve_line(pts)
                if line != last_sent_curve or mtime != last_mtime:
                    ser.write(line)
                    ser.flush()
                    log.info("sent curve %s", line.decode().strip())
                    last_sent_curve = line
                last_mtime = mtime

            now = time.monotonic()
            if now >= next_tick:
                next_tick = now + INTERVAL
                t = read_temp()
                if t is None:
                    log.info("nvidia-smi read failed; sending nothing (board will fail-safe)")
                else:
                    ser.write(b"T %d\n" % t)
            data = ser.read(256)
            if data:
                rx += data
                while b"\n" in rx:
                    line, rx = rx.split(b"\n", 1)
                    line = line.decode("utf-8", "replace").strip()
                    if line.startswith("S "):
                        log.info("%s", line)
                    elif line.startswith("C "):
                        log.info("%s", line)
                if len(rx) > 4096:
                    rx = b""
            time.sleep(0.05)
        except (serial.SerialException, OSError) as e:
            log.info("serial error (%s); reconnecting", e)
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("host stop")
