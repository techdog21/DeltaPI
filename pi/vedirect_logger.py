"""
DeltaPI VE.Direct Logger and System Monitor
-------------------------------------------

This script is designed to run on a Raspberry Pi connected to a Victron VE.Direct solar charge controller. 
It reads serial data from the controller, logs it locally, and periodically uploads it to a remote Flask server. 
It also manages Raspberry Pi system health monitoring, including:

- CPU temperature-based fan control via PWM
- Wi-Fi signal strength and system metrics (disk, memory, uptime)
- Network-aware log uploading with offset tracking and pruning
- Robust error logging to a persistent file

Features:
- Local JSONL logging with automatic pruning of uploaded entries
- Bulk upload of VE.Direct data to a remote API every UPLOAD_INTERVAL seconds
- Periodic system health POSTs to `/status` endpoint
- PWM fan speed control targeting efficient and quiet cooling
- Designed for off-grid solar/RV monitoring setups

Log Files:
- VE.Direct data: /var/log/vedirect/solar_log.jsonl
- Errors:         /var/log/vedirect/vedirect_error.log
- Upload offset:  /var/log/vedirect/sent_offset.txt

Requirements:
- Python 3
- `requests`, `RPi.GPIO`, `pyserial`

Author: DeltaPI Project - Jerry Craft
"""

# Import necessary libraries
import serial
import os
import json
import time
import requests
import subprocess
import socket
import glob
import re
from datetime import datetime, timedelta, timezone
import RPi.GPIO as GPIO

#  ------------------ Configuration ------------------ #
FAN_PIN = 18       # GPIO18 (physical pin 12)
ON_TEMP = 80       # °C (176°F) full speed at 80°C — the SoC's soft-throttle point, so
                   # the fan is flat out exactly when the clock would start dropping
OFF_TEMP = 45      # °C (113°F) fan off below 45°C, so it first spins at RAMP_START (50°C).
                   # Set from a week of logged temps covering a 94°F/34°C afternoon: the
                   # Pi peaked at 52.1°C, so a 50°C turn-on is the highest that still
                   # engages the fan on a hot day — replaying that week, turn-on points of
                   # 55°C and 60°C never fired once. At 50/80 it runs ~21 h across the
                   # week (12% of the time) at 20-21% duty, on the 3 hot days, with one
                   # on/off transition each. That is well clear of the 38-40°C overnight
                   # idle, so it is NOT the old 30/50 failure of parking below idle and
                   # cycling forever (that ran 100% of the time). Cooling here buys only
                   # ~1°C — the point is engagement: the fan stays exercised and proven
                   # instead of sitting untouched for months and first being asked to
                   # work at 80°C, when a seized bearing is indistinguishable from a
                   # healthy 0% and there is no time left to find out.
PWM_FREQ = 25000   # 25 kHz for silent PWM
FAN_MIN_DUTY = 20  # Minimum speed to reliably spin fan
FAN_DUTY_DEADBAND = 10  # ignore sub-10% duty changes so the fan doesn't hunt (and
                        # flood the log) on a ~1-2°C temp wiggle mid-ramp
FAN_HYST = 5       # °C hysteresis at the on/off threshold: once the fan is off it
                   # stays off until temp climbs FAN_HYST above OFF_TEMP, so idling
                   # right at OFF_TEMP doesn't toggle 0%<->min-duty
RAMP_START = OFF_TEMP + FAN_HYST  # °C at which the fan is first allowed to spin. Also
                   # the low anchor of the duty ramp, so turn-on lands exactly on
                   # FAN_MIN_DUTY instead of jumping partway up the curve.

# Log file paths
LOG_PATH = "/var/log/vedirect/solar_log.jsonl"
ERROR_LOG = "/var/log/vedirect/vedirect_error.log"
OFFSET_FILE = "/var/log/vedirect/sent_offset.txt"
# Battery state written by renogy_ble.py (separate service). Merged into each
# uploaded frame if present; the embedded `ts`/`healthy` let the dashboard show
# whether the battery feed is live, stale, or down rather than trusting it blindly.
BATTERY_STATE_PATH = "/var/log/vedirect/battery_state.json"
# Starlink dish snapshot written by starlink_poll.py (separate service), merged
# into each uploaded frame the same way as the battery state.
STARLINK_STATE_PATH = "/var/log/vedirect/starlink_state.json"
POST_SECRET = os.environ.get("POST_SECRET")
if not POST_SECRET:
    print("[FATAL] POST_SECRET environment variable is not set. Exiting.")
    raise SystemExit(1)
# Ensure log directory exists
UPLOAD_INTERVAL = 30     # 30s — upload every other loop cycle
FAN_CHECK_INTERVAL = 10  # 10s — re-read CPU temp / adjust fan. get_pi_temp() spawns a
                         # vcgencmd subprocess, so running it every loop (~1/s) wasted
                         # ~15% CPU; temp changes slowly, so 10s response is plenty.
UPDATES_CHECK_INTERVAL = 86400  # re-check apt for available updates once a day;
                                # loading the apt cache costs ~90 MB, far too heavy to
                                # run on every 30s status post (it thrashed the Pi).
_last_updates_check = 0.0       # throttle state for the apt update-count check
_updates_cached = "unknown"
# Cap each bulk POST well under the server's MAX_CONTENT_LENGTH (1 MB). Without
# this, a backlog that ever grows past 1 MB (e.g. after a stretch of failed
# uploads) gets sent in a single oversized request that the server rejects with
# a 400 forever — the offset never advances, so the backlog can never drain.
MAX_UPLOAD_BYTES = 700_000
BASE_URL = os.environ.get("BASE_URL")
if not BASE_URL:
    print("[FATAL] BASE_URL environment variable is not set. Exiting.")
    raise SystemExit(1)
ARCHIVE_PATH = "/var/log/vedirect/solar_archive.jsonl"
MAX_ARCHIVE_DAYS = 7    # days of local solar backup kept on the Pi (the server keeps 365)
ARCHIVE_PRUNE_INTERVAL = 86400  # rewrite/prune the archive at most once a day
_last_archive_prune = 0         # set on first prune so we don't rewrite every upload

# ------------------ Logging ------------------ #
def log_error(message):
    """
    Append a timestamped message to the error log file.

    Args:
        message (str): The message to log.
    """
    with open(ERROR_LOG, "a") as f:
        timestamp = datetime.now(timezone.utc).isoformat()
        f.write(f"[{timestamp}] {message}\n")


# ------------------ Network Check ------------------ #
def network_ready(host="8.8.8.8", port=53, timeout=3):
    """
    Check if the network is available by attempting a TCP connection.

    Args:
        host (str): Host to test connectivity (default: Google DNS 8.8.8.8).
        port (int): Port to test (default: 53).
        timeout (int): Timeout for the connection in seconds.

    Returns:
        bool: True if network is up, False otherwise.
    """
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


# ------------------ Fan Control ------------------ #
def setup_fan():
    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(FAN_PIN, GPIO.OUT)
        pwm = GPIO.PWM(FAN_PIN, PWM_FREQ)
        pwm.start(0)
        log_error("[Fan] Initialized at 0% duty cycle")
        return pwm, 0
    except Exception as e:
        log_error(f"[Fan] Not found or init failed: {e}")
        return None, 0

def update_fan(pwm, temp, current_duty):
    """
    Adjust fan speed along the OFF_TEMP/ON_TEMP curve (see the constants).
    Fan is completely off below OFF_TEMP. If temp is None (read failed),
    holds the current duty cycle unchanged.
    """
    if pwm is None or temp is None:
        return current_duty
    if temp <= OFF_TEMP:
        new_duty = 0  # Fan fully off
    elif current_duty == 0 and temp < RAMP_START:
        new_duty = 0  # hysteresis band: stay off until temp climbs clear of OFF_TEMP
    elif temp >= ON_TEMP:
        new_duty = 100  # Full speed
    else:
        # Smooth ramp from FAN_MIN_DUTY to 100% between RAMP_START and ON_TEMP.
        # Anchoring the low end at RAMP_START rather than OFF_TEMP is what makes
        # turn-on land on FAN_MIN_DUTY: hysteresis holds the fan off until RAMP_START,
        # so a ramp anchored at OFF_TEMP is already FAN_HYST worth of slope above the
        # floor by the time the fan is allowed to spin, and it snaps straight there.
        # The clamp covers the descending case — fan running, temp back inside the
        # hysteresis band — where the ramp would otherwise fall under the floor and
        # stall the fan while still driving it.
        slope = (100 - FAN_MIN_DUTY) / (ON_TEMP - RAMP_START)
        new_duty = max(FAN_MIN_DUTY, int(FAN_MIN_DUTY + slope * (temp - RAMP_START)))

    # Deadband: only act when the target duty differs from the current by a
    # meaningful amount, so a ~1-2°C temp wiggle mid-ramp doesn't make the fan
    # hunt (and flood the log with a line every check). Terminal states (fully
    # off / full speed) are always honored so we never stick a few percent short.
    terminal = new_duty in (0, 100)
    if new_duty != current_duty and (terminal or abs(new_duty - current_duty) >= FAN_DUTY_DEADBAND):
        pwm.ChangeDutyCycle(new_duty)
        if new_duty == 0:
            GPIO.output(FAN_PIN, GPIO.LOW)  # Ensure pin is LOW at 0%
        log_error(f"[Fan] Adjusted to {new_duty}% (CPU Temp: {temp}°C)")
        return new_duty

    return current_duty


# ------------------ Serial Read ------------------ #
def read_frame(ser):
    """
    Read a frame of VE.Direct data from the serial port.

    Args:
        ser (Serial): The open serial connection.

    Returns:
        dict or None: Parsed key-value pairs from the frame,
                      or None if no complete frame received.
    """
    frame = {}
    empty_count = 0
    while True:
        line = ser.readline().decode('utf-8', errors='ignore').strip()
        if not line:
            empty_count += 1
            if empty_count >= 5:
                return None
            continue
        empty_count = 0
        if line.startswith("Checksum"):
            return frame
        parts = line.split(None, 1)
        if len(parts) == 2:
            key, value = parts
            frame[key] = value


# ------------------ Helpers ------------------ #
def get_pi_temp():
    """
    Current CPU temperature in °C from the thermal sysfs (fast, no subprocess).

    Returns:
        float or None: CPU temperature in °C, or None if unavailable.
    """
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


# System-vitals readers for the status POST. These pull straight from the kernel
# (/proc, /sys, statvfs, a socket) instead of forking uptime/free/df/vcgencmd every
# 30 s — on a 415 MB Pi Zero 2 W those forks (of a ~65 MB Python process) were the
# main steady-state CPU and memory-pressure cost. Each returns 'unknown' on failure.
def _fmt_cpu_temp(c):
    """Format a °C reading as 'X°C / Y°F' (matches the dashboard's parser)."""
    if c is None:
        return "unknown"
    return f"{round(c, 1)}°C / {round(c * 9 / 5 + 32, 1)}°F"


def _read_loadavg():
    """1-minute load average from /proc/loadavg as a string (e.g. '0.42')."""
    try:
        with open("/proc/loadavg") as f:
            return f.read().split()[0]
    except Exception:
        return "unknown"


def _read_uptime():
    """Human uptime like '3 days, 1 hour' from /proc/uptime."""
    try:
        with open("/proc/uptime") as f:
            secs = int(float(f.read().split()[0]))
    except Exception:
        return "unknown"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d} day{'s' if d != 1 else ''}")
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m and not d:
        parts.append(f"{m} minute{'s' if m != 1 else ''}")
    return ", ".join(parts) or "0 minutes"


def _read_memory():
    """'used/total (pct%)' in MB from /proc/meminfo (used = total - available)."""
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0])  # values in kB
        total = info["MemTotal"] // 1024
        avail = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
        used = total - avail
        pct = int(used / total * 100) if total else 0
        return f"{used}/{total} ({pct}%)"
    except Exception:
        return "unknown"


def _read_disk(path="/"):
    """'usedG/totalG (pct%)' from statvfs, matching `df -h` (GiB) closely."""
    try:
        st = os.statvfs(path)
        gib = 1024 ** 3
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        pct = int(round(used / (used + avail) * 100)) if (used + avail) else 0
        return f"{used / gib:.1f}G/{total / gib:.0f}G ({pct}%)"
    except Exception:
        return "unknown"


def _read_backups(backup_dir=None):
    """(count, latest_iso) for the off-box DB backups the puller keeps under
    BACKUP_DIR. latest_iso is the newest backup's snapshot time parsed from its
    filename (falling back to mtime); (0, 'unknown') when none exist yet."""
    d = backup_dir or os.environ.get("BACKUP_DIR", "/var/log/vedirect/backups")
    try:
        files = glob.glob(os.path.join(d, "vedirect-backup-*.db.gz"))
    except Exception:
        return 0, "unknown"
    if not files:
        return 0, "unknown"
    newest = max(files, key=os.path.getmtime)
    m = re.search(r"vedirect-backup-(\d{8}T\d{6}Z)\.db\.gz$", os.path.basename(newest))
    try:
        if m:
            dt = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromtimestamp(os.path.getmtime(newest), timezone.utc)
        latest = dt.isoformat()
    except Exception:
        latest = "unknown"
    return len(files), latest


def _read_os():
    """PRETTY_NAME from /etc/os-release."""
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except Exception:
        pass
    return "unknown"


def _local_ip():
    """Primary LAN IP via a dummy UDP socket (no packet is actually sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "no IP"


def bulk_upload(entries):
    """
    Upload multiple log entries to the remote server in bulk.

    Args:
        entries (list): List of log entries (dicts).

    Returns:
        bool: True if upload succeeded, False otherwise.
    """
    if not network_ready():
        log_error("[Network] Offline: Skipping bulk upload")
        return False
    try:
        headers = {"Authorization": f"Bearer {POST_SECRET}"}
        resp = requests.post(BASE_URL + "/log/bulk", json=entries, headers=headers, timeout=10)
        if resp.status_code == 200:
            return True
        else:
            log_error(f"[Upload] Bulk POST failed: {resp.status_code}")
            return False
    except Exception as e:
        log_error(f"[Upload] Bulk POST exception: {e}")
        return False


def get_last_sent_offset():
    """
    Retrieve the last sent log offset from the offset file.

    Returns:
        int: Last sent offset, or 0 if unavailable.
    """
    try:
        with open(OFFSET_FILE, "r") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def update_last_sent_offset(offset):
    """
    Update the offset file with the new sent log offset.

    Args:
        offset (int): The new offset position.
    """
    try:
        with open(OFFSET_FILE, "w") as f:
            f.write(str(offset))
    except Exception as e:
        log_error(f"[Offset] Save failed: {e}")


def prune_sent_logs():
    """Remove already-uploaded entries from the log file using atomic swap.

    Note: this assumes a single-threaded writer. Lines appended to LOG_PATH
    between the read and the os.replace would be lost.
    """
    try:
        offset = get_last_sent_offset()
        if offset <= 0:
            return

        temp_path = LOG_PATH + ".tmp"
        with open(LOG_PATH, "r") as f:
            f.seek(offset)
            remaining = f.read()

        with open(temp_path, "w") as f:
            f.write(remaining)

        os.replace(temp_path, LOG_PATH)
        update_last_sent_offset(0)
    except Exception as e:
        log_error(f"[Prune] Failed: {e}")


def upload_unsent_logs():
    """
    Upload log entries that were not sent previously.
    """
    if not network_ready():
        log_error("[Network] Offline: Skipping unsent log upload")
        return
    try:
        offset = get_last_sent_offset()
        entries = []
        batch_bytes = 0
        new_offset = offset
        with open(LOG_PATH, "r") as f:
            f.seek(offset)
            # Read line-by-line and stop once the accumulated payload nears the
            # size cap, so a large backlog is uploaded in several requests rather
            # than one oversized POST. Track the byte offset manually (rather than
            # f.tell(), which is unreliable when mixed with iteration) so prune
            # only drops the lines we actually sent; the rest go next cycle.
            for line in iter(f.readline, ""):
                if entries and batch_bytes + len(line) > MAX_UPLOAD_BYTES:
                    break
                new_offset += len(line.encode("utf-8"))
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
                batch_bytes += len(line)
            if entries and bulk_upload(entries):
                update_last_sent_offset(new_offset)
                archive_sent_logs()
                prune_sent_logs()

    except Exception as e:
        log_error(f"[Upload] Bulk error: {e}")


def get_wifi_signal_strength(iface="wlan0"):
    """
    Wi-Fi signal level in dBm from /proc/net/wireless (no subprocess).

    Returns:
        str: e.g. '-52 dBm', or 'unknown' if unavailable.
    """
    try:
        with open("/proc/net/wireless") as f:
            for line in f:
                if line.strip().startswith(iface + ":"):
                    level = line.split()[3].rstrip(".")  # 4th column = signal level (dBm)
                    return f"{int(float(level))} dBm"
    except Exception as e:
        log_error(f"[WiFi] Signal read error: {e}")
    return "unknown"

def prune_archive():
    """Trim the archive to MAX_ARCHIVE_DAYS by rewriting it. This reads and
    rewrites the whole file, so it is throttled to once a day by the caller —
    doing it on every upload meant rewriting tens of MB every 30 s, which is
    needless SD-card wear."""
    try:
        if not os.path.exists(ARCHIVE_PATH):
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_ARCHIVE_DAYS)
        kept = []
        with open(ARCHIVE_PATH, "r") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    ts_str = entry.get("timestamp")
                    if not ts_str:
                        continue
                    ts = datetime.fromisoformat(ts_str)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts >= cutoff:
                        kept.append(line)
                except (json.JSONDecodeError, ValueError, TypeError):
                    log_error(f"[Archive] Skipping malformed entry: {line.strip()[:80]}")
                    continue
        with open(ARCHIVE_PATH, "w") as f:
            f.writelines(kept)
        log_error(f"[Archive] Pruned archive, kept {len(kept)} entries within {MAX_ARCHIVE_DAYS} days")
    except Exception as e:
        log_error(f"[Archive] Prune failed: {e}")


def archive_sent_logs():
    """Append just-sent entries to the archive (cheap, append-only). The
    expensive 14-day prune is rewritten at most once a day, not every upload."""
    try:
        offset = get_last_sent_offset()
        if offset <= 0:
            return

        with open(LOG_PATH, "r") as f:
            sent_data = f.read(offset)
        with open(ARCHIVE_PATH, "a") as f:
            f.write(sent_data)

        global _last_archive_prune
        if time.time() - _last_archive_prune > ARCHIVE_PRUNE_INTERVAL:
            prune_archive()
            _last_archive_prune = time.time()
    except Exception as e:
        log_error(f"[Archive] Failed: {e}")


def send_pi_status(current_duty, fan_available=True, serial_connected=False):
    """
    Send the Raspberry Pi's system status and fan speed to the remote server.

    Args:
        current_duty (int): Current fan duty cycle (%).
        fan_available (bool): Whether the fan is available.
        serial_connected (bool): Whether the VE.Direct serial connection is active.
    """
    if not network_ready():
        log_error("[Network] Offline: Skipping Pi status POST")
        return

    def safe(cmd, parse):
        """Run a shell command and parse its output, returning 'unknown' on any failure."""
        try:
            return parse(subprocess.check_output(cmd).decode())
        except Exception:
            return "unknown"

    # System vitals — read straight from the kernel instead of forking
    # uptime/free/df/vcgencmd every 30 s (see the _read_* helpers above).
    uptime = _read_uptime()
    cpu_temp = _fmt_cpu_temp(get_pi_temp())
    disk = _read_disk("/")
    memory = _read_memory()
    cpu_load = _read_loadavg()          # 1-min load average (feeds the Pi CPU chart)
    # SSID still needs a wireless-tools call; the IP comes from a socket (no fork).
    ssid = safe(["iwgetid", "-r"], lambda x: x.strip() or "not connected") + f" ({_local_ip()})"
    wifi_signal = get_wifi_signal_strength()
    hostname = socket.gethostname()
    os_version = _read_os()
    # Available-updates count. Loading the apt cache costs ~90 MB, which is brutal
    # to run every 30s on a 415 MB Pi (it caused swap thrash) — and the count barely
    # changes. So refresh it once a day and reuse the cached value in between.
    global _last_updates_check, _updates_cached
    if _last_updates_check == 0.0 or time.time() - _last_updates_check > UPDATES_CHECK_INTERVAL:
        _updates_cached = safe(
            ["bash", "-c", "apt list --upgradeable 2>/dev/null | wc -l"],
            lambda x: str(int(x.strip()) - 1) + " available updates"
        )
        _last_updates_check = time.time()
    updates = _updates_cached
    backup_count, backup_latest = _read_backups()

    # Prepare payload for status POST
    payload = {
        "uptime": uptime,
        "cpu_temp": cpu_temp,
        "disk": disk,
        "memory": memory,
        "cpu_load": cpu_load,
        "ssid": ssid,
        "wifi_signal": wifi_signal,
        "fan_speed": f"{current_duty}%" if fan_available else "N/A",
        "pi_name": hostname,
        "pi_os": os_version,
        "pi_updates": updates,
        "controller": "Connected" if serial_connected else "No controller detected",
        "backup_count": str(backup_count),
        "backup_latest": backup_latest,
    }

    try:
        # Send the status POST request
        headers = {"Authorization": f"Bearer {POST_SECRET}"}
        status_url = BASE_URL + "/status"
        # POST the status data
        r = requests.post(status_url, json=payload, headers=headers, timeout=5)
        # Check the response status
        if r.status_code != 200:
            log_error(f"[Status] POST failed: {r.status_code} {r.text}")
    except Exception as e:
        log_error(f"[Status] Exception: {e}")

def backfill_from_archive():
    """If server has no data, replay local archive to repopulate after a redeploy."""
    if not network_ready():
        return

    try:
        entries = []
        if not os.path.exists(ARCHIVE_PATH):
            log_error("[Backfill] No archive file found")
            return

        with open(ARCHIVE_PATH, "r") as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue

        if not entries:
            log_error("[Backfill] Archive empty")
            return

        # Probe server with a single entry; dedup means a non-zero "inserted"
        # count tells us the server has no record of this timestamp yet.
        headers = {"Authorization": f"Bearer {POST_SECRET}"}
        resp = requests.post(
            BASE_URL + "/log/bulk",
            json=entries[:1],
            headers=headers,
            timeout=10
        )
        result = resp.json()

        # If server inserted it, server was empty — send everything
        if result.get("inserted", 0) > 0:
            log_error(f"[Backfill] Server looks fresh, replaying {len(entries)} archived entries")
            BATCH = 50
            for i in range(0, len(entries), BATCH):
                batch = entries[i:i + BATCH]
                bulk_upload(batch)
                time.sleep(1)  # Be gentle on rate limits
            log_error("[Backfill] Archive replay complete")
        else:
            log_error("[Backfill] Server already has data, skipping backfill")

    except Exception as e:
        log_error(f"[Backfill] Failed: {e}")

def read_battery_state():
    """Return a compact battery summary from battery_state.json (written by the
    renogy_ble poller), or None if absent/unreadable. The embedded `ts` and
    `healthy` flags let the dashboard judge freshness — we do not drop stale
    data here, so a frozen feed shows up as 'stale' rather than vanishing."""
    try:
        with open(BATTERY_STATE_PATH) as f:
            s = json.load(f)
    except Exception:
        return None
    bank = s.get("bank") or {}
    return {
        "ts": s.get("timestamp"),
        "healthy": s.get("healthy"),
        "ok": s.get("ok_count"),
        "total": s.get("total"),
        "soc": bank.get("soc"),
        "voltage": bank.get("voltage"),
        "current": bank.get("current"),
        "power": bank.get("power"),
        "remaining_ah": bank.get("remaining_ah"),
        "capacity_ah": bank.get("capacity_ah"),
        "per": [{"id": b.get("id"), "ok": b.get("ok"), "soc": b.get("soc"),
                 "current": b.get("current"), "temps_f": b.get("temps_f"),
                 "status_words": b.get("status_words"),
                 "charge_status": b.get("charge_status"),
                 "limits_raw": b.get("limits_raw"),
                 "aux_temps_raw": b.get("aux_temps_raw"),
                 "cell_delta": (round(max(b["cells_v"]) - min(b["cells_v"]), 3)
                                if b.get("cells_v") else None)}
                for b in s.get("batteries", [])],
    }

def read_starlink_state():
    """Return the Starlink dish snapshot (written by starlink_poll), or None."""
    try:
        with open(STARLINK_STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return None

# ------------------ Main ------------------ #
def main():
    """
    Main loop for VE.Direct Logger:
    - Initializes fan control
    - Opens serial port
    - Reads and logs VE.Direct frames
    - Uploads data to the remote server
    - Monitors Pi health and controls fan
    """
    log_error("[System] Starting vedirect_logger")
    pwm, current_duty = setup_fan()

    SERIAL_RETRY_INTERVAL = 60  # seconds between reconnect attempts
    try:
        ser = None
        try:
            ser = serial.Serial('/dev/ttyUSB0', 19200, timeout=5)
            log_error("[Serial] Connected to /dev/ttyUSB0")
        except Exception as e:
            log_error(f"[Serial] Not available, running without controller: {e}")

        fan_available = pwm is not None
        upload_unsent_logs()
        backfill_from_archive()
        send_pi_status(current_duty, fan_available, serial_connected=(ser is not None))
        log_error("[System] Startup complete — initial status posted")
        last_prune_check = time.time()
        last_status_time = time.time()
        last_serial_retry = time.time()
        last_fan_check = time.time()

        while True:
            try:
                # Retry serial connection periodically if not connected
                if ser is None and time.time() - last_serial_retry > SERIAL_RETRY_INTERVAL:
                    last_serial_retry = time.time()
                    try:
                        ser = serial.Serial('/dev/ttyUSB0', 19200, timeout=5)
                        log_error("[Serial] Reconnected to /dev/ttyUSB0")
                    except Exception:
                        pass  # stay in no-controller mode

                if ser is not None:
                    frame = read_frame(ser)
                    if frame:
                        frame["timestamp"] = datetime.now(timezone.utc).isoformat()
                        battery = read_battery_state()
                        if battery:
                            frame["battery"] = battery  # measured SOC/load from the BLE poller
                        starlink = read_starlink_state()
                        if starlink:
                            frame["starlink"] = starlink  # dish status/location from starlink_poll
                        try:
                            with open(LOG_PATH, "a") as f:
                                json.dump(frame, f)
                                f.write("\n")
                        except Exception as e:
                            log_error(f"[Log] Local write failed: {e}")

                if time.time() - last_prune_check > UPLOAD_INTERVAL:
                    upload_unsent_logs()
                    last_prune_check = time.time()

                if time.time() - last_status_time > UPLOAD_INTERVAL:
                    send_pi_status(current_duty, fan_available, serial_connected=(ser is not None))
                    last_status_time = time.time()

                # Throttled: get_pi_temp() spawns a vcgencmd subprocess, too costly to
                # run every loop on a Zero 2 W. Temp drifts slowly, so 10s is plenty.
                if time.time() - last_fan_check > FAN_CHECK_INTERVAL:
                    temp = get_pi_temp()
                    current_duty = update_fan(pwm, temp, current_duty)
                    last_fan_check = time.time()

            except serial.SerialException as e:
                log_error(f"[Serial] Lost connection: {e}")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
            except Exception as e:
                log_error(f"[Loop] Error: {e}")

            time.sleep(15)

    finally:
        if ser is not None:
            try:
                ser.close()
                log_error("[Serial] Connection closed")
            except Exception:
                pass
        if pwm is not None:
            pwm.stop()
            GPIO.cleanup()
        log_error("[System] PWM stopped and GPIO cleaned up")


if __name__ == "__main__":

    main()

