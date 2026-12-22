# PC case-fan PWM controller - MicroPython, ESP32 (Windows host)
# Modeled on the Linux GPU fan controller (same pins, PWM, tach, protocol).
#
# Host -> board (115200 baud, newline terminated):
#   T <temp>        temperature in C (also accepts a bare number, e.g. 55)
#   C t:d,t:d,...   set fan curve, saved to curve.txt ("C" alone prints it)
#   Q               print current curve
#   M <duty>        manual duty override (held until A, or until fail-safe)
#   A               leave manual mode, back to curve
#   S  or  ?        status
# Board -> host:
#   S id=ESP32_FAN temp=<t|NA> duty=<pct> rpm=<rpm> failsafe=<0|1> manual=<0|1>
import sys, select, time, os
from machine import Pin, PWM
import machine

ID = "ESP32_FAN"
PWM_PIN = 25          # fan PWM wire (blue on most desktop 4-pin fans)
TACH_PIN = 26         # fan tach wire (green on most desktop 4-pin fans), pull-up
PWM_FREQ = 25000      # 25 kHz per Intel 4-wire fan spec
PULSES_PER_REV = 2
TIMEOUT_MS = 15000    # no valid temp for this long -> fail-safe
HEARTBEAT_MS = 5000   # status line rate while in fail-safe
FAILSAFE_DUTY = 100
T_HARD = 80           # always 100% at or above this
D_MIN, D_MAX = 20, 100   # 20% floor keeps case fans from stalling
MAX_POINTS = 10
CURVE_PATH = "curve.txt"
DEFAULT_CURVE = [(40, 25), (55, 50), (65, 75), (75, 100)]

# Fans at 100% immediately on boot (safe until the first temp arrives)
pwm = PWM(Pin(PWM_PIN), freq=PWM_FREQ, duty_u16=65535)

def set_duty(pct):
    pct = max(0, min(100, int(pct)))
    pwm.duty_u16(65535 if pct >= 100 else pct * 65535 // 100)
    return pct

# Tach via ESP32 hardware pulse counter with glitch filter (25 kHz PWM noise)
TACH_FILTER_NS = 10000
MAX_RPM = 30000
tach_pin = Pin(TACH_PIN, Pin.IN, Pin.PULL_UP)
rpm = 0
tach = None
try:
    tach = machine.Counter(0, tach_pin, direction=machine.Counter.UP,
                           edge=machine.Counter.FALLING, filter_ns=TACH_FILTER_NS)
    tach.value(0)
except Exception:
    tach = None
_last_cnt_ms = time.ticks_ms()

def update_rpm():
    global rpm, _last_cnt_ms
    if tach is None:
        return
    now = time.ticks_ms()
    dt = time.ticks_diff(now, _last_cnt_ms)
    if dt >= 1000:
        n = tach.value(0)
        _last_cnt_ms = now
        r = int(n * 60000 / (PULSES_PER_REV * dt))
        rpm = r if r <= MAX_RPM else -1

def clamp_duty(d):
    try:
        d = int(float(d))
    except (ValueError, TypeError):
        return None
    return max(D_MIN, min(D_MAX, d))

def parse_curve_body(body):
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
        if d is None or t < -20 or t > 130:
            return None
        pts.append((t, d))
    if not pts or len(pts) > MAX_POINTS:
        return None
    pts.sort(key=lambda p: p[0])
    for i in range(1, len(pts)):
        if pts[i][0] <= pts[i - 1][0]:
            return None
    return pts

def load_curve():
    try:
        with open(CURVE_PATH, "r") as f:
            raw = f.read().strip()
        if raw.startswith("C"):
            raw = raw[1:].strip()
        pts = parse_curve_body(raw)
        if pts:
            return pts
    except Exception:
        pass
    return list(DEFAULT_CURVE)

def save_curve(pts):
    try:
        with open(CURVE_PATH, "w") as f:
            f.write(",".join("%d:%d" % (t, d) for t, d in pts) + "\n")
        return True
    except OSError:
        return False

curve_pts = load_curve()

def curve(t):
    if t >= T_HARD:
        return D_MAX
    pts = curve_pts
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        t0, d0 = pts[i - 1]
        t1, d1 = pts[i]
        if t <= t1:
            return int(d0 + (t - t0) * (d1 - d0) / (t1 - t0) + 0.5)
    return pts[-1][1]

def w(s):
    sys.stdout.write(s + "\n")

def format_curve():
    return "C " + ",".join("%d:%d" % (t, d) for t, d in curve_pts)

def status(temp, duty, fs, man):
    w("S id=%s temp=%s duty=%d rpm=%d failsafe=%d manual=%d" %
      (ID, "NA" if temp is None else ("%.1f" % temp if temp != int(temp) else str(int(temp))),
       duty, rpm, 1 if fs else 0, 1 if man is not None else 0))

def parse_temp(s):
    try:
        t = float(s.strip())
    except ValueError:
        return None
    if -20 <= t <= 130:
        return t
    return None

def main():
    global curve_pts
    duty = set_duty(FAILSAFE_DUTY)
    temp = None
    failsafe = True
    manual = None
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
                if not line:
                    pass
                elif line[0] in "Tt" or line[0].isdigit() or line[0] in "-.":
                    body = line[1:] if line[0] in "Tt" else line
                    t = parse_temp(body)
                    if t is not None:
                        temp = t
                        last_valid = time.ticks_ms()
                        failsafe = False
                        duty = set_duty(manual if manual is not None else curve(t))
                        update_rpm()
                        status(temp, duty, failsafe, manual)
                elif line[0] in "Cc":
                    body = line[1:].strip()
                    if not body:
                        w(format_curve())
                    else:
                        pts = parse_curve_body(body)
                        if pts:
                            curve_pts = pts
                            ok = save_curve(pts)
                            w("C ok n=%d saved=%d" % (len(pts), 1 if ok else 0))
                            if temp is not None and not failsafe and manual is None:
                                duty = set_duty(curve(temp))
                                status(temp, duty, failsafe, manual)
                        else:
                            w("C err")
                elif line[0] in "Qq":
                    w(format_curve())
                elif line[0] in "Mm":
                    d = clamp_duty(line[1:].strip())
                    if d is None:
                        w("M err")
                    else:
                        manual = d
                        if not failsafe:
                            duty = set_duty(manual)
                        update_rpm()
                        status(temp, duty, failsafe, manual)
                elif line[0] in "Aa":
                    manual = None
                    if temp is not None and not failsafe:
                        duty = set_duty(curve(temp))
                    status(temp, duty, failsafe, manual)
                elif line[0] in "S?":
                    update_rpm()
                    status(temp, duty, failsafe, manual)
            elif len(buf) < 128:
                buf += ch
            else:
                buf = ""
        update_rpm()
        now = time.ticks_ms()
        ref = last_valid if last_valid is not None else boot_ms
        if time.ticks_diff(now, ref) > TIMEOUT_MS:
            if not failsafe or duty != FAILSAFE_DUTY:
                failsafe = True
                manual = None   # fail-safe cancels a manual override
                duty = set_duty(FAILSAFE_DUTY)
            if time.ticks_diff(now, last_hb) >= HEARTBEAT_MS:
                last_hb = now
                status(temp, duty, failsafe, manual)

try:
    main()
finally:
    set_duty(100)   # any exit leaves the fans at full speed
