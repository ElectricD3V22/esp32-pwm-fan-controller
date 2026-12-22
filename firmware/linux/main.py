# GPU temperature-following PWM fan controller (MicroPython, ESP32)
# Host sends "T <celsius>\n" over USB serial; board replies
# "S temp=<t> duty=<pct> rpm=<rpm> failsafe=<0|1>".
# Curve: "C t1:d1,t2:d2,...\n" sets points (saved to curve.txt).
# "Q\n" prints current curve as "C ...".
import sys, select, time
from machine import Pin, PWM

PWM_PIN = 25          # fan blue wire (PWM)
TACH_PIN = 26         # fan yellow wire (tach), internal pull-up
PWM_FREQ = 25000      # 25 kHz per Intel 4-wire fan spec
PULSES_PER_REV = 2
TIMEOUT_MS = 5000     # no valid "T" line for this long -> fail-safe 100%
HEARTBEAT_MS = 1000   # status line rate while in fail-safe
T_HARD = 85           # always 100% at or above this
D_MIN, D_MAX = 15, 100   # 15% min: tested 2026-10-29, ~3420 RPM, restarts from stop
MAX_POINTS = 10
CURVE_PATH = "curve.txt"
DEFAULT_CURVE = [(40, 15), (85, 100)]  # same as prior hardcoded curve

# Fan at 100% immediately on boot
pwm = PWM(Pin(PWM_PIN), freq=PWM_FREQ, duty_u16=65535)

def set_duty(pct):
    pct = max(0, min(100, pct))
    pwm.duty_u16(65535 if pct >= 100 else pct * 65535 // 100)
    return pct

# Tach: the 25 kHz PWM couples into the tach wire (~25k false edges/s).
# Count with the ESP32 hardware pulse counter (PCNT) and its glitch filter.
import machine
TACH_FILTER_NS = 10000
MAX_RPM = 30000
tach_pin = Pin(TACH_PIN, Pin.IN, Pin.PULL_UP)
tach = machine.Counter(0, tach_pin, direction=machine.Counter.UP,
                       edge=machine.Counter.FALLING, filter_ns=TACH_FILTER_NS)
tach.value(0)

rpm = 0
_last_cnt_ms = time.ticks_ms()
def update_rpm():
    global rpm, _last_cnt_ms
    now = time.ticks_ms()
    dt = time.ticks_diff(now, _last_cnt_ms)
    if dt >= 1000:
        n = tach.value(0)
        _last_cnt_ms = now
        r = int(n * 60000 / (PULSES_PER_REV * dt))
        rpm = r if r <= MAX_RPM else -1

def clamp_duty(d):
    try:
        d = int(d)
    except (ValueError, TypeError):
        return None
    if d < D_MIN:
        d = D_MIN
    if d > D_MAX:
        d = D_MAX
    return d

def parse_curve_body(body):
    """Parse 't1:d1,t2:d2,...' into sorted unique-temp points, or None."""
    body = body.strip()
    if not body:
        return None
    pts = []
    for part in body.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            return None
        ts, ds = part.split(":", 1)
        try:
            t = int(float(ts.strip()))
        except ValueError:
            return None
        d = clamp_duty(ds.strip())
        if d is None:
            return None
        if t < -20 or t > 130:
            return None
        pts.append((t, d))
    if not pts or len(pts) > MAX_POINTS:
        return None
    pts.sort(key=lambda p: p[0])
    # reject duplicate / non-ascending temps
    for i in range(1, len(pts)):
        if pts[i][0] <= pts[i - 1][0]:
            return None
    return pts

def load_curve():
    try:
        with open(CURVE_PATH, "r") as f:
            raw = f.read().strip()
        # accept either "C ..." or bare "t:d,..."
        if raw.startswith("C"):
            raw = raw[1:].strip()
        pts = parse_curve_body(raw)
        if pts:
            return pts
    except OSError:
        pass
    except Exception:
        pass
    return list(DEFAULT_CURVE)

def save_curve(pts):
    body = ",".join("%d:%d" % (t, d) for t, d in pts)
    try:
        with open(CURVE_PATH, "w") as f:
            f.write(body + "\n")
        return True
    except OSError:
        return False

curve_pts = load_curve()

def curve(t):
    if t >= T_HARD:
        return D_MAX
    pts = curve_pts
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
            if t1 == t0:
                return d1
            return int(d0 + (t - t0) * (d1 - d0) / (t1 - t0) + 0.5)
    return pts[-1][1]

def format_curve():
    return "C " + ",".join("%d:%d" % (t, d) for t, d in curve_pts)

def status(temp, duty, fs):
    sys.stdout.write("S temp=%s duty=%d rpm=%d failsafe=%d\n" %
                     ("NA" if temp is None else temp, duty, rpm, 1 if fs else 0))

def main():
    global curve_pts
    duty = set_duty(100)
    temp = None
    failsafe = True
    last_valid = None
    boot_ms = time.ticks_ms()
    last_hb = 0
    buf = ""
    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)
    while True:
        if poll.poll(50):
            ch = sys.stdin.read(1)
            if ch in ("\n", "\r"):
                line = buf.strip()
                buf = ""
                if line.startswith("T"):
                    try:
                        t = int(float(line[1:].strip()))
                        if -20 <= t <= 130:
                            temp = t
                            last_valid = time.ticks_ms()
                            failsafe = False
                            duty = set_duty(curve(t))
                            update_rpm()
                            status(temp, duty, failsafe)
                    except ValueError:
                        pass
                elif line.startswith("C"):
                    pts = parse_curve_body(line[1:])
                    if pts:
                        curve_pts = pts
                        ok = save_curve(pts)
                        sys.stdout.write("C ok n=%d saved=%d\n" % (len(pts), 1 if ok else 0))
                        if temp is not None and not failsafe:
                            duty = set_duty(curve(temp))
                            status(temp, duty, failsafe)
                    else:
                        sys.stdout.write("C err\n")
                elif line == "Q" or line.startswith("Q"):
                    sys.stdout.write(format_curve() + "\n")
            elif len(buf) < 128:
                buf += ch
            else:
                buf = ""
        update_rpm()
        now = time.ticks_ms()
        ref = last_valid if last_valid is not None else boot_ms
        if time.ticks_diff(now, ref) > TIMEOUT_MS or last_valid is None:
            if not failsafe:
                failsafe = True
            if duty != 100:
                duty = set_duty(100)
            if time.ticks_diff(now, last_hb) >= HEARTBEAT_MS:
                last_hb = now
                status(temp, duty, failsafe)

try:
    main()
finally:
    set_duty(100)   # any exit (error or Ctrl-C) leaves the fan at full speed
