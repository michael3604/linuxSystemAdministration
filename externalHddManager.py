#!/usr/bin/env python3
'''
Licence:
Copyright 2026 Michael Neumeier
Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

For technical documentation please see function "parse_arguments" a bit further down.
'''

import argparse
import fcntl
import gzip
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "lib"))
from messages import inf, vrb, wrn, err, set_verbose  # noqa: E402


# Function to set up and handle command-line arguments using argparse
def parse_arguments(argv=None):
    class CustomFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawTextHelpFormatter):  # so \n works for newlines and f ... {parser.prog} works for filename
        def _get_help_string(self, action):  # show only defaults that carry information, no "(default: False)"
            return action.help if action.default in (None, False) else super()._get_help_string(action)
    parser = argparse.ArgumentParser(formatter_class=CustomFormatter)
    parser.description = (
        "Owns the rotating, LUKS-encrypted btrfs backup disks on USB: mounts them on request, maintains them at night,\n"
        "watches their health and powers them off whenever nothing needs them, so they can be removed safely.")
    technical_documentation = '''
technical documentation:
    basic idea:
    One daemon owns the backup disk; scripts and people only talk to it through the options above (files in <runDir>).
    The disk is powered only while something needs it.

    disk
      - recognised by its LUKS UUID (<luksUuids>), opened as /dev/mapper/<mapper> with --allow-discards and <keyFile>,
        mounted to <mountPoint> (keep it immutable: chattr +i) with skip_balance. Without <mountPoint>/<dataDir> it is
        not a backup disk: unmounted again, error.
      - off = umount, close LUKS, udisksctl power-off (spun down, safe to remove). Its sysfs USB port is kept in
        <runDir>/usbPort; when no known disk is present the port is toggled off/on and the disk awaited <portSettleSeconds> s.
      - holders (requests and --mount) pause maintenance: scrub and balance are cancelled (resumable), a trim is awaited.
        Maintenance continues when nothing holds the disk any more. --request refuses an interactive shell as caller
        (it would hold the disk until logout); people use --hold or --mount. A request held longer than
        <requestMaxHours> h causes a warning (once per request); if the disk is already held when the window starts, a
        warning (once per night). A request during the window, like the nightly backup, is normal and quiet.
      - forced operations run regardless of interval and window, are paused by holders like automatic maintenance, and
        return once the daemon accepted them.
      - removed while mounted: warning and clean-up (lazy umount, close LUKS). <diskMetaDir>/mounted exists from mount to
        clean unmount; found at mount it means "not unmounted properly" -> warning.
      - on start the daemon adopts what it finds; scrub/balance runs it did not start are cancelled and resumed later.
    maintenance window <windowStart>-<windowEnd> h in <timezone> (DST safe)
      - once per night: mount, health snapshot, then rebalance -> trim -> scrub, each only if due, then power off.
        Rebalance frees chunks, trim discards them, scrub reads everything.
      - rebalance: due after <balanceIntervalDays> days, or when it can free space: unallocated < <balanceMinUnallocatedPercent> %
        of the device AND unused space inside data chunks >= <balanceMinSlackPercent> %. Runs btrfs balance -dusage=0, then
        -dusage=50,limit=10 -musage=50,limit=4. Stopped with cancel, never pause (a paused balance resumes at mount).
      - trim: due after <trimIntervalDays> days if discards reach the disk (DISC-MAX > 0), else marked unsupported.
        Cannot be cancelled, so no automatic start in the last <trimNoStartMinutes> minutes of the window.
      - scrub: due when the last FULL pass is older than <scrubIntervalDays> days. A paused pass is resumed if this host
        started it less than <scrubMaxPassDays> days ago (btrfs keeps resume data on the host), else restarted.
        Errors: result=errors, affected paths from the kernel log into an error log, warning at every mount until
        lastScrub is deleted; no automatic re-scrub. The old marker <mountPoint>/scrubbed counts as last scrub.
      - window end: automatic maintenance is cancelled; a disk still mounted causes a warning naming the holders, a
        --mount an additional one stating since when.
      - a failed unmount (busy) warns once and is retried every <retryDelay> s; when it finally succeeds, a second
        warning says the disk is now safe to remove.
    health
      - snapshot = smartctl -j -x -d <smartDevType>, btrfs device stats and space, at every mount and unmount and at least
        every <smartMaxAgeHours> h while mounted. Space and btrfs figures only while mounted (else btrfs would report
        the root file system below the empty mount point).
        <time>_<event>.kv: the compared values (key=value); <time>_<event>.json.gz: the complete raw data.
      - stored on the host and on the disk, thinned every night by the time in the file name: all snapshots for
        <keepAllDays> days, then the last of each day up to <keepDailyDays> days, then the last of each month up to
        <keepMonthlyDays> days. Scrub error logs are kept <keepMonthlyDays> days, never thinned.
      - a UAS USB bridge that rejects SMART (ATA pass-through) is switched to usb-storage before the disk is opened:
        runtime quirk vid:pid:u in /sys/module/usb_storage/parameters/quirks plus a clean power cycle, once per
        enclosure and daemon run (the quirk is lost at reboot and set again at the next mount).
      - compared to the previous snapshot of the same disk (host history, else the one on the disk): increase of a SMART
        raw value in <smartWatch> (192 = power lost while spinning) or of a btrfs error counter, or failed SMART
        health -> warning.
      - free space (unallocated + unused inside data chunks) below <fullWarnPercent> % -> warning, at most once a day.
      - no backup disk seen for <maxDaysWithoutDisk> days -> warning, once per night.
    operation
      - python 3.13 standard library, root only; systemd unit written by --install with this script's path as called
        (symlinks kept: install via /scripts/... and the service follows every new deployment behind /scripts)
        Restart=always, KillMode=mixed. SIGTERM: stop maintenance, power off unless held. An unclean exit is reported
        at the next start.
      - messages via lib/messages.py (format of lib/messages.lib.bsh, pushover when not on a terminal); a repeated
        failure is reported once until it recovers; failed mount/unmount is retried every <retryDelay> s.
      - all external programs go through class System, replaced by tests/test_externalHddManager.py.
    files
      <runDir>/state.json, requests/, manual, commands/   daemon state, holders, --unmount and forced operations
      <stateDir>/lastSeen, running, disks/<LUKS-UUID>/    last disk seen, unclean-exit marker, snapshots and task logs
      <mountPoint>/<diskMetaDir>/ on the disk             lastBalance lastTrim lastScrub (finished, started, host, result),
                                                          scrubInProgress, mounted, smart/ (snapshots), scrub/ (error logs)
'''
    extended_help = (technical_documentation
                     + f"\nconfiguration {DEFAULT_CONFIG_FILE}: key=value, lists space separated on one line, # starts a comment,\n"
                     + "unknown keys are errors\n"
                     + "\n".join(f"      {k}={_fmt(v[0])}" + (f"  ({v[2]})" if v[2] else "") for k, v in CONFIG_SPEC.items()))

    class Help2Action(argparse.Action):  # --help plus technical documentation and configuration
        def __init__(self, option_strings, dest, **kwargs):
            super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

        def __call__(self, parser, namespace, values, option_string=None):
            parser.print_help()
            print(extended_help)
            parser.exit()
    parser.add_argument('--help2', action=Help2Action, help='show this help plus the technical documentation and the configuration keys')
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--daemon',  action='store_true', help='run the daemon (normally as systemd service); only one may run')
    actions.add_argument('--request', action='store_true', help='for scripts: request the disk for the calling process (its parent, sudo skipped;\n'
                         'identified by pid and process start time) and wait until it is mounted and acknowledged.\n'
                         'Ends with --release or when that process ends. Exit 1 without disk, on error or timeout')
    actions.add_argument('--release', action='store_true', help='end the request(s) of the calling process')
    actions.add_argument('--hold',    action='store_true', help='request the disk for this command itself until Ctrl+C')
    actions.add_argument('--mount',   action='store_true', help='like --request, but the disk stays mounted after this command until --unmount\n'
                         '(or a reboot)')
    actions.add_argument('--unmount', action='store_true', help='refused (exit 1) while a --request holds the disk. Otherwise end --mount, stop\n'
                         'all maintenance incl. forced operations, skip automatic maintenance for the rest\n'
                         'of this window, power off and wait until the disk is safe to remove')
    actions.add_argument('--smart',   action='store_true', help='force a health snapshot')
    actions.add_argument('--trim',    action='store_true', help='force a trim')
    actions.add_argument('--balance', action='store_true', help='force a rebalance')
    actions.add_argument('--scrub',   action='store_true', help='force a scrub (a paused pass is resumed)')
    actions.add_argument('--fullMaintenance', action='store_true', help='force rebalance, trim, scrub and a health snapshot')
    actions.add_argument('--status',  action='store_true', help='show daemon state, holders, tasks, disk markers and scrub progress')
    actions.add_argument('--printConfig', action='store_true', help='print a configuration file with all defaults')
    actions.add_argument('--install', action='store_true', help='check tools, create/validate the configuration, make the mount point immutable,\n'
                         'write and enable the systemd unit, (re)start it; safe to repeat after updates')
    actions.add_argument('--uninstall', action='store_true', help='stop, disable and remove the systemd unit; configuration and logs stay')
    parser.add_argument('--later',   action='store_true', help='with --unmount: only end --mount; power off once maintenance is done')
    parser.add_argument('--timeout', type=int, default=None, help='seconds to wait for --request, --mount, --unmount; default: requestTimeout')
    parser.add_argument('--config',  default=DEFAULT_CONFIG_FILE, help='configuration file')
    parser.add_argument('-v', '--verbose', action='store_true', help='enable verbose output')
    args = parser.parse_args(argv)
    if args.later and not args.unmount:
        parser.error("--later only works with --unmount")
    return args


# ============================================================
# configuration
# ============================================================
DEFAULT_CONFIG_FILE = "/etc/3604/externalHddManager.conf"

CONFIG_SPEC = {  # key: (default, type, note); types int, str, strlist, intlist. Notes only where the documentation does not explain the key
    "luksUuids":               ([], "strlist", "required"),
    "mapper":                  ("backup-data", "str", ""),
    "keyFile":                 ("/root/keyfiles/backupHDD/backup-HDD.key", "str", ""),
    "mountPoint":              ("/mnt/external-HDD", "str", ""),
    "dataDir":                 ("data", "str", ""),
    "diskMetaDir":             (".externalHddManager", "str", ""),
    "runDir":                  ("/run/externalHddManager", "str", ""),
    "stateDir":                ("/var/lib/externalHddManager", "str", ""),
    "timezone":                ("Europe/Berlin", "str", ""),
    "windowStart":             (23, "int", ""),
    "windowEnd":               (6, "int", ""),
    "scrubIntervalDays":       (30, "int", ""),
    "scrubMaxPassDays":        (14, "int", ""),
    "balanceIntervalDays":     (30, "int", ""),
    "balanceMinUnallocatedPercent": (10, "int", ""),
    "balanceMinSlackPercent":  (5, "int", ""),
    "fullWarnPercent":         (10, "int", ""),
    "trimIntervalDays":        (7, "int", ""),
    "trimNoStartMinutes":      (15, "int", ""),
    "smartDevType":            ("sat", "str", ""),
    "smartWatch":              ([5, 10, 184, 187, 188, 192, 196, 197, 198, 199], "intlist", ""),
    "smartMaxAgeHours":        (24, "int", ""),
    "maxDaysWithoutDisk":      (10, "int", ""),
    "keepAllDays":             (15, "int", ""),
    "keepDailyDays":           (183, "int", ""),
    "keepMonthlyDays":         (1096, "int", ""),
    "requestTimeout":          (600, "int", "seconds"),
    "requestMaxHours":         (12, "int", ""),
    "retryDelay":              (300, "int", ""),
    "portSettleSeconds":       (30, "int", ""),
    "tick":                    (2, "int", "seconds between daemon decisions"),
}


def _fmt(value):
    return " ".join(str(v) for v in value) if isinstance(value, list) else str(value)


class ConfigError(Exception):
    pass


class Config:
    def __init__(self, path=None, overrides=None):
        values = {k: (list(v[0]) if isinstance(v[0], list) else v[0]) for k, v in CONFIG_SPEC.items()}
        problems = []
        raw = dict(overrides or {})
        if path and os.path.exists(path):
            with open(path) as f:
                for no, line in enumerate(f, 1):
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" not in line:
                        problems.append(f"{path}:{no}: expected key=value")
                        continue
                    key, value = (s.strip() for s in line.split("=", 1))
                    value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()  # comment after the value
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    raw.setdefault(key, value)  # overrides win
        for key, value in raw.items():
            if key not in CONFIG_SPEC:
                problems.append(f"unknown configuration key '{key}'")
                continue
            kind = CONFIG_SPEC[key][1]
            try:
                if not isinstance(value, str):
                    values[key] = value
                elif kind == "int":
                    values[key] = int(value)
                elif kind == "strlist":
                    values[key] = value.split()
                elif kind == "intlist":
                    values[key] = [int(v) for v in value.split()]
                else:
                    values[key] = value
            except ValueError:
                problems.append(f"invalid value for {key}: '{value}' (expected {kind})")
        bad = [u for u in values["luksUuids"] if not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", u)]
        if bad:
            problems.append(f"luksUuids: not a UUID: {' '.join(bad)} (one line, space separated, no quotes)")
        for h in ("windowStart", "windowEnd"):
            if not 0 <= values[h] <= 23:
                problems.append(f"{h} must be 0-23")
        if values["windowStart"] == values["windowEnd"]:
            problems.append("windowStart and windowEnd must differ")
        try:
            ZoneInfo(values["timezone"])
        except Exception:
            problems.append(f"unknown timezone '{values['timezone']}'")
        if problems:
            raise ConfigError("; ".join(problems))
        self.__dict__.update(values)
        self.tz = ZoneInfo(self.timezone)
        self.mnt = Path(self.mountPoint)
        self.meta = self.mnt / self.diskMetaDir
        self.run = Path(self.runDir)
        self.state = Path(self.stateDir)


def config_text():
    lines = ["# /etc/3604/externalHddManager.conf - meaning of every key: externalHddManager.py --help2"]
    for key, (default, _kind, note) in CONFIG_SPEC.items():
        line = f"{key}=" if key == "luksUuids" else f"#{key}={_fmt(default)}"
        lines.append(f"{line:60} # {note}" if note else line)
    return "\n".join(lines) + "\n"


def print_config():
    print(config_text(), end="")


# ============================================================
# small helpers
# ============================================================
def read_kv(path):
    try:
        with open(path) as f:
            return dict(line.rstrip("\n").split("=", 1) for line in f if "=" in line)
    except OSError:
        return {}


def write_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_kv(path, **values):
    write_atomic(path, "".join(f"{k}={v}\n" for k, v in values.items()))


def iso(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


# ============================================================
# system access - the only place that touches programs, /dev, /sys and /proc (replaced in tests)
# ============================================================
class System:
    def __init__(self, root="/"):
        self.root = Path(root)

    def p(self, path):
        return self.root / str(path).lstrip("/")

    def run(self, cmd, timeout=3600):
        vrb("exec:", shlex.join(cmd))
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: command not found")
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")

    def spawn(self, cmd, log_path):
        vrb("spawn:", shlex.join(cmd))
        with open(log_path, "a") as log:
            log.write(f"### {iso(self.time())} {shlex.join(cmd)}\n")
            log.flush()
            return subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def time(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)

    def which(self, program):
        return shutil.which(program)

    def hostname(self):
        return socket.gethostname()

    def write_sys(self, path, text):
        with open(self.p(path), "w") as f:
            f.write(text)

    def proc_stat(self, pid):
        '''returns (comm, ppid, starttime) of a process or None'''
        try:
            with open(self.p(f"/proc/{pid}/stat")) as f:
                data = f.read()
        except OSError:
            return None
        comm = data[data.index("(") + 1:data.rindex(")")]
        fields = data[data.rindex(")") + 2:].split()
        return comm, int(fields[1]), fields[19]

    def proc_tty(self, pid):
        '''controlling terminal of a process, e.g. "/dev/pts/5", or "" if it has none'''
        try:
            with open(self.p(f"/proc/{pid}/stat")) as f:
                data = f.read()
            if int(data[data.rindex(")") + 2:].split()[4]) == 0:  # tty_nr
                return ""
            return os.readlink(self.p(f"/proc/{pid}/fd/0"))
        except (OSError, ValueError, IndexError):
            return ""

    def proc_cmdline(self, pid):
        try:
            with open(self.p(f"/proc/{pid}/cmdline"), "rb") as f:
                return [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            return []


# ============================================================
# notifications with de-duplication
# ============================================================
class Notifier:
    def __init__(self):
        self.active = set()

    def warn_once(self, key, *text):
        if key in self.active:
            vrb("(repeated)", *text)
            return
        self.active.add(key)
        wrn(*text)

    def clear(self, key):
        self.active.discard(key)


# ============================================================
# the disk
# ============================================================
class Disk:
    OK, NODISK, FAIL = "ok", "nodisk", "fail"

    def __init__(self, cfg, sysm, note):
        self.cfg, self.sys, self.note = cfg, sysm, note
        self.uuid = None          # LUKS UUID of the mounted (or last mounted) disk
        self.error = ""
        self.port_file = cfg.run / "usbPort"
        self.uas_tried = set()    # "vid:pid" already switched to usb-storage in this daemon run

    # ---- inspection ----
    def present_uuid(self):
        for u in self.cfg.luksUuids:
            if self.sys.p(f"/dev/disk/by-uuid/{u}").exists():
                return u
        return None

    def is_open(self):
        return self.sys.p(f"/dev/mapper/{self.cfg.mapper}").exists()

    def is_mounted(self):
        return self.sys.run(["mountpoint", "-q", str(self.cfg.mnt)]).returncode == 0

    def stack(self):
        '''(disk name, LUKS UUID) below the open mapper, e.g. ("sdd", "0d11...") or (None, None)'''
        r = self.sys.run(["lsblk", "-J", "-s", "-o", "NAME,TYPE,FSTYPE,UUID", f"/dev/mapper/{self.cfg.mapper}"])
        found = {"disk": None, "uuid": None}

        def walk(nodes):
            for n in nodes:
                if n.get("type") == "disk" and not found["disk"]:
                    found["disk"] = n.get("name")
                if n.get("fstype") == "crypto_LUKS" and not found["uuid"]:
                    found["uuid"] = n.get("uuid")
                walk(n.get("children") or [])
        try:
            walk(json.loads(r.stdout).get("blockdevices", []))
        except (ValueError, AttributeError):
            pass
        return found["disk"], found["uuid"]

    def usb_port(self, disk):
        d = self.sys.p(f"/sys/block/{disk}/device")
        try:
            d = d.resolve(strict=True)
        except OSError:
            return None
        sys_root = self.sys.p("/sys/devices").resolve()
        while sys_root in d.parents and not (d / "busnum").exists():
            d = d.parent
        port = d / "port"
        if (port / "disable").exists():
            return "/" + str(port.resolve().relative_to(self.sys.root.resolve()))
        return None

    def usb_bridge(self, disk):
        '''(vendor id, product id, driver) of the USB bridge in front of the disk, e.g. ("0bc2", "231a", "uas"), or None'''
        try:
            d = self.sys.p(f"/sys/block/{disk}/device").resolve(strict=True)
        except OSError:
            return None
        sys_root = self.sys.p("/sys/devices").resolve()
        child = None
        while sys_root in d.parents and not (d / "busnum").exists():
            d, child = d.parent, d
        try:
            vid, pid = (d / "idVendor").read_text().strip(), (d / "idProduct").read_text().strip()
        except OSError:
            return None
        driver = ""
        if child is not None and (child / "driver").exists():
            driver = (child / "driver").resolve().name
        return vid, pid, driver

    def _smart_via_usb_storage(self, uuid):
        '''Many UAS bridges reject ATA pass-through, so SMART fails. Before the disk is opened, switch such a bridge to
        usb-storage (runtime quirk vid:pid:u, lost at reboot) and re-enumerate it with a clean power cycle.
        Returns the UUID if the disk came back, None if nothing was done or it did not come back.'''
        r = self.sys.run(["lsblk", "-no", "PKNAME", f"/dev/disk/by-uuid/{uuid}"])
        disk = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
        bridge = self.usb_bridge(disk) if disk else None
        if not bridge or bridge[2] != "uas" or f"{bridge[0]}:{bridge[1]}" in self.uas_tried:
            return None
        probe = self.sys.run(["smartctl", "-i", "-d", self.cfg.smartDevType, f"/dev/{disk}"])
        if probe.returncode & 2 == 0 and "Identity failed" not in probe.stdout:
            return None  # SMART works over UAS
        vid, pid = bridge[0], bridge[1]
        self.uas_tried.add(f"{vid}:{pid}")
        port = self.usb_port(disk)
        if not port:
            return None
        quirks_file = "/sys/module/usb_storage/parameters/quirks"
        try:
            current = [q for q in self.sys.p(quirks_file).read_text().strip().split(",") if q]
        except OSError:
            current = []
        entry = f"{vid}:{pid}:u"
        if entry not in current:
            try:
                self.sys.write_sys(quirks_file, ",".join(current + [entry]))
            except OSError as e:
                wrn(f"could not set usb-storage quirk {entry}: {e}")
                return None
        inf(f"USB bridge {vid}:{pid} rejects SMART under UAS - switching it to usb-storage (re-enumerating /dev/{disk})")
        self.sys.run(["udisksctl", "power-off", "-b", f"/dev/{disk}"])  # clean stop before the port goes down
        write_atomic(self.port_file, port + "\n")
        self._power_on_port()
        return self.present_uuid()

    def discard_supported(self):
        r = self.sys.run(["lsblk", "-bdno", "DISC-MAX", f"/dev/mapper/{self.cfg.mapper}"])
        try:
            return int(r.stdout.strip() or 0) > 0
        except ValueError:
            return False

    # ---- actions ----
    def _power_on_port(self):
        if not self.port_file.exists():
            return
        port = self.port_file.read_text().strip()
        vrb(f"no known disk present, toggling USB port {port}")
        try:
            self.sys.write_sys(f"{port}/disable", "1")
            self.sys.sleep(2)
            self.sys.write_sys(f"{port}/disable", "0")
        except OSError as e:
            self.note.warn_once("port", f"could not toggle USB port {port}: {e}")
            return
        self.sys.run(["udevadm", "settle", "--timeout=30"])
        deadline = self.sys.time() + self.cfg.portSettleSeconds
        while self.present_uuid() is None and self.sys.time() < deadline:
            self.sys.sleep(1)
        if self.present_uuid():
            self.port_file.unlink(missing_ok=True)
            self.note.clear("port")

    def mount(self):
        '''returns OK, NODISK or FAIL (reason in self.error)'''
        self.error = ""
        uuid = self.present_uuid()
        if uuid is None and not self.is_open():
            self._power_on_port()
            uuid = self.present_uuid()
        if uuid is None and not self.is_open():
            self.error = "no known backup disk present"
            return self.NODISK
        if not self.is_open():
            uuid = self._smart_via_usb_storage(uuid) or uuid
            r = self.sys.run(["cryptsetup", "open", "--allow-discards", "--key-file", self.cfg.keyFile,
                              f"/dev/disk/by-uuid/{uuid}", self.cfg.mapper])
            if r.returncode:
                self.error = f"cryptsetup open {uuid} failed: {r.stderr.strip()}"
                return self.FAIL
        uuid = self.stack()[1] or uuid
        if not self.is_mounted():
            r = self.sys.run(["mount", "-o", "skip_balance", f"/dev/mapper/{self.cfg.mapper}", str(self.cfg.mnt)])
            if r.returncode:
                self.error = f"mount failed: {r.stderr.strip()}"
                return self.FAIL
        if not (self.cfg.mnt / self.cfg.dataDir).is_dir():
            self.error = f"{self.cfg.mnt / self.cfg.dataDir} missing - not a backup disk?"
            self.unmount(power_off=False, clean=False)
            return self.FAIL
        self.uuid = uuid
        for sub in ("smart", "scrub"):
            (self.cfg.meta / sub).mkdir(parents=True, exist_ok=True)
        marker = self.cfg.meta / "mounted"
        if marker.exists():
            old = read_kv(marker)
            wrn(f"backup disk {uuid} was not unmounted properly (mounted on {old.get('host', '?')} "
                f"since {old.get('since', '?')}) - check the last backup on it")
        write_kv(marker, host=self.sys.hostname(), since=iso(self.sys.time()))
        r = self.sys.run(["btrfs", "balance", "status", str(self.cfg.mnt)])
        if "paused" in r.stdout:  # skip_balance leaves an interrupted balance paused; never let it resume by itself
            self.sys.run(["btrfs", "balance", "cancel", str(self.cfg.mnt)])
        write_kv(self.cfg.state / "lastSeen", time=int(self.sys.time()), uuid=uuid)
        inf(f"backup disk {uuid} mounted at {self.cfg.mnt}")
        return self.OK

    def unmount(self, power_off=True, clean=True):
        '''returns True when nothing is mounted/open any more (and the disk is powered off if requested)'''
        self.error = ""
        if not self.is_mounted() and not self.is_open():
            return True
        disk, _uuid = self.stack() if self.is_open() else (None, None)
        port = self.usb_port(disk) if disk else None
        marker = self.cfg.meta / "mounted"
        if self.is_mounted():
            if clean:
                marker.unlink(missing_ok=True)
            r = self.sys.run(["umount", str(self.cfg.mnt)])
            if r.returncode:
                if clean:
                    write_kv(marker, host=self.sys.hostname(), since=iso(self.sys.time()))
                users = self.sys.run(["fuser", "-vm", str(self.cfg.mnt)])
                procs = [f"{cmd} (pid {pid})" for pid, cmd in
                         re.findall(r"^\s*(?:\S+:)?\s*\S+\s+(\d+)\s+\S+\s+(\S+)\s*$", users.stderr + users.stdout, re.M)]
                self.error = (f"umount {self.cfg.mnt} failed ({r.stderr.strip()}), used without --request by: "
                              f"{', '.join(procs) if procs else users.stderr.strip()[:300]}")
                return False
        if self.is_open():
            r = self.sys.run(["cryptsetup", "close", self.cfg.mapper])
            if r.returncode:
                self.error = f"cryptsetup close {self.cfg.mapper} failed: {r.stderr.strip()}"
                return False
        if power_off and disk:
            if port:
                write_atomic(self.port_file, port + "\n")
            else:
                self.note.warn_once("noport", f"USB port of /dev/{disk} not found - powering on again needs replugging")
            r = self.sys.run(["udisksctl", "power-off", "-b", f"/dev/{disk}"])
            if r.returncode:
                self.error = f"power-off of /dev/{disk} failed: {r.stderr.strip()}"
                return False
            inf(f"backup disk {self.uuid} (/dev/{disk}) unmounted and powered off - safe to remove")
        else:
            inf(f"backup disk {self.uuid} unmounted")
        return True

    def vanished(self):
        '''True if LUKS is open but the underlying disk is gone (removed without unmounting)'''
        return self.is_open() and self.uuid is not None and not self.sys.p(f"/dev/disk/by-uuid/{self.uuid}").exists()

    def cleanup_vanished(self):
        wrn(f"backup disk {self.uuid} disappeared while mounted - removed without unmounting? Cleaning up.")
        self.sys.run(["umount", "-l", str(self.cfg.mnt)])
        if self.sys.run(["cryptsetup", "close", self.cfg.mapper]).returncode:
            self.sys.run(["dmsetup", "remove", "--force", self.cfg.mapper])
        if self.is_open() or self.is_mounted():
            self.note.warn_once("vanished", f"cleanup after removal incomplete, check {self.cfg.mnt} and /dev/mapper/{self.cfg.mapper}")


# ============================================================
# health snapshots
# ============================================================
class Health:
    def __init__(self, cfg, sysm, note, disk):
        self.cfg, self.sys, self.note, self.disk = cfg, sysm, note, disk
        self.last = {}  # uuid -> epoch of last snapshot

    def host_dir(self, uuid):
        d = self.cfg.state / "disks" / uuid
        d.mkdir(parents=True, exist_ok=True)
        return d

    def usage(self):
        '''space figures of the MOUNTED backup disk in bytes, or None.
        Never measure an unmounted mount point: btrfs would report the root file system below it.'''
        if not self.disk.is_mounted():
            return None
        out = self.sys.run(["btrfs", "filesystem", "usage", "-b", str(self.cfg.mnt)]).stdout

        def num(pattern):
            m = re.search(pattern, out, re.M)
            return int(m.group(1)) if m else None
        size, unalloc = num(r"Device size:\s+(\d+)"), num(r"Device unallocated:\s+(\d+)")
        free_est = num(r"Free \(estimated\):\s+(\d+)")  # btrfs' own figure: unused in data chunks + unallocated/data ratio
        ratio = re.search(r"Data ratio:\s+([\d.]+)", out)
        data = re.search(r"^Data,[^:]*:\s*Size:(\d+),\s*Used:(\d+)", out, re.M)
        if size and unalloc is not None and free_est is not None and ratio and float(ratio.group(1)) > 0:
            slack = max(0, round(free_est - unalloc / float(ratio.group(1))))
        elif size and unalloc is not None and data:
            slack = int(data.group(1)) - int(data.group(2))
        else:
            self.note.warn_once("usage", f"cannot parse 'btrfs filesystem usage -b {self.cfg.mnt}'")
            return None
        self.note.clear("usage")
        return {"size": size, "unallocated": unalloc, "dataSlack": slack, "free": unalloc + slack,
                "unallocatedPct": 100 * unalloc / size, "dataSlackPct": 100 * slack / size, "freePct": 100 * (unalloc + slack) / size}

    def last_time(self, uuid):
        if uuid not in self.last:
            files = sorted(self.host_dir(uuid).glob("*.kv"))
            self.last[uuid] = files[-1].stat().st_mtime if files else 0
        return self.last[uuid]

    def snapshot(self, event):
        disk, uuid = self.disk.stack()
        uuid = uuid or self.disk.uuid
        if not disk or not uuid:
            vrb("no disk for a health snapshot")
            return
        now = self.sys.time()
        base = f"{stamp(now)}_{event}"
        hdir = self.host_dir(uuid)
        summary = {}

        r = self.sys.run(["smartctl", "-j", "-x", "-d", self.cfg.smartDevType, f"/dev/{disk}"])
        try:
            smart = json.loads(r.stdout)
        except ValueError:
            smart = None
        if smart:
            for a in (smart.get("ata_smart_attributes") or {}).get("table", []):
                summary[f"smart.{a['id']}.{a['name']}"] = a.get("raw", {}).get("value", 0)
            passed = (smart.get("smart_status") or {}).get("passed")
            if passed is not None:
                summary["smart.health"] = 0 if passed else 1
        if not any(k.startswith("smart.") for k in summary):
            bridge = self.disk.usb_bridge(disk)
            if bridge and bridge[2] == "uas":  # automatic switch to usb-storage at mount did not happen or did not help
                vid, pid, _ = bridge
                hint = (f"UAS bridge {vid}:{pid} blocks ATA pass-through and is still on UAS - the automatic switch to "
                        f"usb-storage happens at the next mount; if it persists: --unmount, then --smart")
            else:
                hint = f"USB bridge {':'.join(bridge[:2]) if bridge else '?'} - check smartDevType (sat, sat,12, usbjmicron ...)"
            self.note.warn_once(f"nosmart-{uuid}", f"no SMART data from /dev/{disk}: {hint}")

        stats = subprocess.CompletedProcess([], 0, "", "")
        usage = None
        if self.disk.is_mounted():  # on the empty mount point btrfs would report the root file system
            stats = self.sys.run(["btrfs", "device", "stats", str(self.cfg.mnt)])
            for name, value in re.findall(r"\]\.(\w+)\s+(\d+)", stats.stdout):
                summary[f"btrfs.{name}"] = int(value)
            usage = self.usage()
        if usage:
            summary.update({"fs.sizeBytes": usage["size"], "fs.unallocatedBytes": usage["unallocated"],
                            "fs.dataSlackBytes": usage["dataSlack"]})
            day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            if usage["freePct"] < self.cfg.fullWarnPercent:
                self.note.warn_once(f"full-{uuid}-{day}", f"backup disk {uuid} is getting full: {usage['free'] / 1e9:.0f} GB "
                                    f"({usage['freePct']:.1f} %) free, warning below {self.cfg.fullWarnPercent} %")

        raw = {"event": event, "time": iso(now), "host": self.sys.hostname(), "uuid": uuid, "device": f"/dev/{disk}",
               "smartctl": smart if smart else r.stdout + r.stderr, "btrfsDeviceStats": stats.stdout}
        write_atomic(hdir / f"{base}.json.gz", gzip.compress(json.dumps(raw, indent=1).encode(), mtime=0))
        write_atomic(hdir / f"{base}.kv", "".join(f"{k}={v}\n" for k, v in summary.items()))
        try:
            for ext in ("json.gz", "kv"):
                write_atomic(self.cfg.meta / "smart" / f"{base}.{ext}", (hdir / f"{base}.{ext}").read_bytes())
        except OSError as e:
            self.note.warn_once(f"metawrite-{uuid}", f"could not write health log to the disk: {e}")
        self.last[uuid] = now

        prev = [f for f in sorted(hdir.glob("*.kv")) if f.name != f"{base}.kv"]
        if not prev:
            prev = [f for f in sorted((self.cfg.meta / "smart").glob("*.kv")) if f.name != f"{base}.kv"]
        if not prev:
            vrb(f"first health snapshot of disk {uuid}")
            return
        findings = self.compare(read_summary(prev[-1]), summary)
        if findings:
            with open(hdir / f"{base}.kv", "a") as f:
                f.write(f"# findings vs {prev[-1].name}: {'; '.join(findings)}\n")
            wrn(f"backup disk {uuid} ({event}): {'; '.join(findings)}")

    def compare(self, old, new):
        findings = []
        if new.get("smart.health") == 1:
            findings.append("SMART overall health FAILED")
        watch = {str(i) for i in self.cfg.smartWatch}
        for key, value in new.items():
            parts = key.split(".")
            relevant = parts[0] == "btrfs" or (parts[0] == "smart" and parts[1] in watch)
            if relevant and key in old and value > old[key]:
                findings.append(f"{key} {old[key]}->{value}")
        return findings


def read_summary(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if line and not line.startswith("#"):
            k, _, v = line.partition("=") if "=" in line else line.partition(" ")  # "key value": files before 2026-12-13
            try:
                out[k] = int(v)
            except ValueError:
                pass
    return out


SNAPSHOT_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{6}Z)_[A-Za-z]+\.(kv|json|json\.gz)$")


def thin_snapshots(directory, now, keep_all, keep_daily, keep_monthly):
    '''all snapshots up to keep_all days, then the last of each UTC day up to keep_daily, then the last of each
    month up to keep_monthly, older ones deleted. Age from the file name, so copies on a disk back from cold
    storage are judged correctly. Returns the number of deleted files.'''
    groups = {}
    for f in Path(directory).glob("*"):
        m = SNAPSHOT_NAME.match(f.name)
        if m:
            groups.setdefault(f.name.split(".", 1)[0], []).append((m.group(1), f))
    last_of_day, last_of_month = {}, {}
    for base in sorted(groups):  # ascending: the last one per period wins
        last_of_day[base[:10]] = base
        last_of_month[base[:7]] = base
    deleted = 0
    for base, files in groups.items():
        taken = datetime.strptime(files[0][0], "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
        age = (now - taken) / 86400
        keep = (age <= keep_all or (age <= keep_daily and last_of_day[base[:10]] == base)
                or (age <= keep_monthly and last_of_month[base[:7]] == base))
        if not keep:
            for _, f in files:
                f.unlink(missing_ok=True)
                deleted += 1
    return deleted


# ============================================================
# maintenance tasks: balance, trim, scrub
# ============================================================
class Task:
    name = "task"
    marker_name = ""

    def __init__(self, cfg, sysm, note, disk, health):
        self.cfg, self.sys, self.note, self.disk, self.health = cfg, sysm, note, disk, health
        self.proc = None
        self.cancelling = False
        self.forced = False
        self.retry_at = 0.0  # after a failure: no automatic restart before this time

    @property
    def running(self):
        return self.proc is not None

    @property
    def marker(self):
        return self.cfg.meta / self.marker_name

    def last_finished(self):
        try:
            return float(read_kv(self.marker).get("finished", 0))
        except ValueError:
            return 0.0

    def age_days(self):
        return (self.sys.time() - self.last_finished()) / 86400

    def log(self):
        return self.health.host_dir(self.disk.uuid) / f"{self.name}.log"

    def poll(self):
        if self.proc is None:
            return False
        rc = self.proc.poll()
        if rc is None:
            return False
        self.proc = None
        cancelled, self.cancelling = self.cancelling, False
        if cancelled:
            vrb(f"{self.name} cancelled (rc {rc})")
        else:
            self.finished(rc)
        return True

    def cancel(self, reason):
        if self.proc is None:
            return
        self.cancelling = True
        self.do_cancel()
        try:
            self.proc.wait(timeout=3600)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.poll()
        inf(f"{self.name} stopped: {reason}")

    def do_cancel(self):
        pass

    def due(self):
        raise NotImplementedError

    def start(self):
        raise NotImplementedError

    def finished(self, rc):
        raise NotImplementedError

    def failed(self, text):
        self.retry_at = self.sys.time() + self.cfg.retryDelay
        self.note.warn_once(f"{self.name}-{self.disk.uuid}", text)

    def succeeded(self):
        self.retry_at = 0.0
        self.note.clear(f"{self.name}-{self.disk.uuid}")


class BalanceTask(Task):
    name, marker_name = "balance", "lastBalance"

    def due(self):
        if self.age_days() > self.cfg.balanceIntervalDays:
            return True
        u = self.health.usage()  # only worth it if it can free something
        return bool(u) and u["unallocatedPct"] < self.cfg.balanceMinUnallocatedPercent \
            and u["dataSlackPct"] >= self.cfg.balanceMinSlackPercent

    def start(self):
        mnt = str(self.cfg.mnt)
        script = (f"btrfs balance start -dusage=0 {shlex.quote(mnt)} && "
                  f"btrfs balance start -dusage=50,limit=10 -musage=50,limit=4 {shlex.quote(mnt)}")
        self.proc = self.sys.spawn(["/bin/sh", "-c", script], self.log())
        self.started = self.sys.time()
        inf(f"rebalance started on {self.disk.uuid}")

    def do_cancel(self):
        self.sys.run(["btrfs", "balance", "cancel", str(self.cfg.mnt)])

    def finished(self, rc):
        if rc != 0:
            self.failed(f"rebalance on {self.disk.uuid} failed (rc {rc}), see {self.log()}")
            return
        self.succeeded()
        write_kv(self.marker, finished=int(self.sys.time()), started=int(self.started), host=self.sys.hostname(), result="ok")
        u = self.health.usage()
        inf(f"rebalance on {self.disk.uuid} done"
            + (f", unallocated {u['unallocatedPct']:.1f} %, unused in data chunks {u['dataSlackPct']:.1f} %" if u else ""))


class TrimTask(Task):
    name, marker_name = "trim", "lastTrim"

    def due(self):
        if self.age_days() <= self.cfg.trimIntervalDays:
            return False
        if not self.disk.discard_supported():
            write_kv(self.marker, finished=int(self.sys.time()), host=self.sys.hostname(), result="unsupported")
            inf(f"trim skipped on {self.disk.uuid}: discards do not reach the disk")
            return False
        return True

    def start(self):
        self.proc = self.sys.spawn(["fstrim", "-v", str(self.cfg.mnt)], self.log())
        self.started = self.sys.time()
        inf(f"trim started on {self.disk.uuid}")

    def cancel(self, reason):  # fstrim cannot be cancelled: wait for it
        if self.proc is not None:
            inf(f"waiting for trim to finish ({reason})")
            self.proc.wait()
            self.poll()

    def finished(self, rc):
        if rc != 0:
            self.failed(f"trim on {self.disk.uuid} failed (rc {rc}), see {self.log()}")
            return
        self.succeeded()
        write_kv(self.marker, finished=int(self.sys.time()), started=int(self.started), host=self.sys.hostname(), result="ok")
        inf(f"trim on {self.disk.uuid} done")


class ScrubTask(Task):
    name, marker_name = "scrub", "lastScrub"

    @property
    def progress_marker(self):
        return self.cfg.meta / "scrubInProgress"

    def last_finished(self):
        last = super().last_finished()
        legacy = self.cfg.mnt / "scrubbed"  # written by the old backup-simple.bsh, only after a clean scrub
        if not last and legacy.exists():
            last = legacy.stat().st_mtime
        return last

    def has_errors(self):
        return read_kv(self.marker).get("result") == "errors"

    def due(self):
        return not self.has_errors() and self.age_days() > self.cfg.scrubIntervalDays

    def status(self):
        r = self.sys.run(["btrfs", "scrub", "status", str(self.cfg.mnt)])
        m = re.search(r"^Status:\s*(\w+)", r.stdout, re.M)
        return m.group(1) if m else ""

    def start(self):
        prog = read_kv(self.progress_marker)
        mode = "start"
        try:
            started = float(prog.get("started", 0))
        except ValueError:
            started = 0
        if (self.status() in ("aborted", "interrupted") and prog.get("host") == self.sys.hostname()
                and self.sys.time() - started < self.cfg.scrubMaxPassDays * 86400):
            mode = "resume"
        else:
            started = self.sys.time()
            write_kv(self.progress_marker, started=int(started), host=self.sys.hostname())
        self.started = started
        self.proc = self.sys.spawn(["btrfs", "scrub", mode, "-B", str(self.cfg.mnt)], self.log())
        inf(f"scrub {mode} on {self.disk.uuid}")

    def do_cancel(self):
        self.sys.run(["btrfs", "scrub", "cancel", str(self.cfg.mnt)])

    def finished(self, rc):
        status = self.status()
        with open(self.log(), "a") as f:
            f.write(self.sys.run(["btrfs", "scrub", "status", str(self.cfg.mnt)]).stdout)
        if status != "finished":
            self.failed(f"scrub on {self.disk.uuid} ended unexpectedly (status '{status}', rc {rc}) - will resume")
            return
        self.succeeded()
        now = self.sys.time()
        if rc == 0:
            write_kv(self.marker, finished=int(now), started=int(self.started), host=self.sys.hostname(), result="ok")
            inf(f"scrub of {self.disk.uuid} finished without errors")
        else:  # rc 3 = uncorrectable errors; data is single-copy, affected files must be re-copied from the source
            log = self.health.host_dir(self.disk.uuid) / f"{stamp(now)}_scrub-errors.log"
            j = self.sys.run(["journalctl", "-k", "--no-pager", "--since", f"@{int(self.started)}"])
            lines = [line for line in j.stdout.splitlines()
                     if "BTRFS" in line and re.search(r"error|csum|checksum", line, re.I)]
            write_atomic(log, "\n".join(lines) + "\n")
            try:
                write_atomic(self.cfg.meta / "scrub" / log.name, log.read_text())
            except OSError:
                pass
            paths = sorted({m for line in lines for m in re.findall(r"path: ([^)]*)", line)})
            write_kv(self.marker, finished=int(now), started=int(self.started), host=self.sys.hostname(),
                     result="errors", log=log.name)
            wrn(f"scrub of {self.disk.uuid} found errors (rc {rc}), see {log}"
                + (f"; affected: {'; '.join(paths[:5])}" + (" ..." if len(paths) > 5 else "") if paths else ""))
        self.progress_marker.unlink(missing_ok=True)
        (self.cfg.mnt / "scrubbed").unlink(missing_ok=True)


# ============================================================
# requests, manual mount, commands (files in runDir)
# ============================================================
class Channel:
    def __init__(self, cfg, sysm):
        self.cfg, self.sys = cfg, sysm
        self.req_dir = cfg.run / "requests"
        self.cmd_dir = cfg.run / "commands"
        self.manual_file = cfg.run / "manual"
        self.state_file = cfg.run / "state.json"

    def setup(self):
        for d in (self.req_dir, self.cmd_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cfg.run, 0o755)

    # ---- daemon side ----
    def requests(self):
        '''names of live requests; requests of vanished processes are removed'''
        names = []
        for f in sorted(self.req_dir.glob("*")):
            if f.name.startswith("."):
                continue
            kv = read_kv(f)
            st = self.sys.proc_stat(kv.get("pid", "0"))
            if st is None or st[2] != kv.get("startTime"):
                vrb(f"dropping request {f.name}: process gone")
                f.unlink(missing_ok=True)
                continue
            names.append(f.name)
        return names

    def request_info(self, name):
        return read_kv(self.req_dir / name)

    def manual(self):
        return read_kv(self.manual_file) if self.manual_file.exists() else None

    def take_commands(self):
        cmds = []
        for f in sorted(self.cmd_dir.glob("*.cmd")):
            kv = read_kv(f)
            kv["id"] = f.stem
            f.unlink(missing_ok=True)
            cmds.append(kv)
        return cmds

    def answer(self, cmd, ok, message):
        write_kv(self.cmd_dir / f"{cmd['id']}.result", ok=int(ok), message=message)

    def write_state(self, state):
        write_atomic(self.state_file, json.dumps(state, indent=1))

    # ---- client side ----
    def read_state(self):
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def daemon_alive(self):
        st = self.read_state()
        stat = self.sys.proc_stat(st.get("pid", 0))
        return stat is not None and stat[2] == st.get("pidStart")

    def send(self, op, **extra):
        cid = f"{int(self.sys.time() * 1000)}-{os.getpid()}-{random.randrange(10**6)}"
        write_kv(self.cmd_dir / f"{cid}.cmd", op=op, **extra)
        return cid

    def wait_answer(self, cid, timeout):
        result = self.cmd_dir / f"{cid}.result"
        deadline = self.sys.time() + timeout
        while self.sys.time() < deadline:
            if result.exists():
                kv = read_kv(result)
                result.unlink(missing_ok=True)
                return kv.get("ok") == "1", kv.get("message", "")
            self.sys.sleep(1)
        (self.cmd_dir / f"{cid}.cmd").unlink(missing_ok=True)
        return False, f"no answer from the daemon within {timeout}s"


# ============================================================
# the daemon
# ============================================================
ORDER = ("balance", "trim", "scrub")


class Daemon:
    def __init__(self, cfg, sysm):
        self.cfg, self.sys = cfg, sysm
        self.note = Notifier()
        self.disk = Disk(cfg, sysm, self.note)
        self.health = Health(cfg, sysm, self.note, self.disk)
        self.tasks = {t.name: t for t in (BalanceTask(cfg, sysm, self.note, self.disk, self.health),
                                           TrimTask(cfg, sysm, self.note, self.disk, self.health),
                                           ScrubTask(cfg, sysm, self.note, self.disk, self.health))}
        self.chan = Channel(cfg, sysm)
        self.forced = set()          # forced operations waiting or running: balance trim scrub smart
        self.due = {}                # automatic tasks due on the current disk (evaluated at mount)
        self.night_done = None       # night key whose nightly check is done
        self.suppressed = None       # night key in which --unmount suppressed automatic maintenance
        self.was_window = None
        self.next_mount_try = 0.0
        self.next_unmount_try = 0.0
        self.unmount_snapped = False
        self.unmount_failed_since = None   # time of the first failed attempt of the current unmount, else None
        self.unmount_failures = 0
        self.pending_unmount = []
        self.prev_holders = []
        self.held_warned = None      # night key in which "window started while held" was reported
        self.state = {}
        self.stop = False
        st = sysm.proc_stat(os.getpid())
        self.pid_start = st[2] if st else ""

    # ---- time ----
    def local_now(self):
        return datetime.fromtimestamp(self.sys.time(), self.cfg.tz)

    def in_window(self, t):
        s, e = self.cfg.windowStart, self.cfg.windowEnd
        return (t.hour >= s or t.hour < e) if s > e else (s <= t.hour < e)

    def night_key(self, t):
        return (t.replace(tzinfo=None) - timedelta(hours=self.cfg.windowEnd)).date().isoformat()

    def window_minutes_left(self, t):
        end = t.replace(hour=self.cfg.windowEnd, minute=0, second=0, microsecond=0)
        if end <= t:
            end = (end.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=self.cfg.tz)
        return (end.timestamp() - t.timestamp()) / 60

    # ---- state ----
    def set_state(self, name, served=(), message=""):
        state = {"state": name, "served": list(served), "message": message, "disk": self.disk.uuid,
                 "tasks": {n: ("forced" if t.forced else "auto") for n, t in self.tasks.items() if t.running},
                 "forced": sorted(self.forced), "manual": self.chan.manual(),
                 "pid": os.getpid(), "pidStart": self.pid_start}
        if state != {k: v for k, v in self.state.items() if k != "time"}:
            vrb(f"state: {name} {list(served)} {message}")
            self.state = dict(state, time=self.sys.time())
            self.chan.write_state(self.state)

    def running_task(self):
        return next((t for t in self.tasks.values() if t.running), None)

    def stop_tasks(self, reason, only_auto=False):
        for t in self.tasks.values():
            if t.running and not (only_auto and t.forced):
                t.cancel(reason)

    # ---- mount / unmount with back-off ----
    def try_mount(self):
        if self.sys.time() < self.next_mount_try:
            return Disk.FAIL
        self.set_state("mounting")
        rc = self.disk.mount()
        if rc == Disk.OK:
            self.note.clear("mount")
            self.next_mount_try = 0
            self.after_mount()
            return rc
        self.next_mount_try = self.sys.time() + self.cfg.retryDelay
        self.set_state("error", message=self.disk.error)
        if rc == Disk.FAIL:
            self.note.warn_once("mount", f"mounting backup disk failed: {self.disk.error} (retry every {self.cfg.retryDelay}s)")
        return rc

    def after_mount(self):
        self.unmount_snapped = False
        self.health.snapshot("mount")
        scrub = self.tasks["scrub"]
        if scrub.has_errors():
            wrn(f"backup disk {self.disk.uuid} has unresolved scrub errors, see {scrub.marker} - delete it to scrub again")
        self.evaluate_due()

    def evaluate_due(self):
        self.due = {name: task.due() for name, task in self.tasks.items()}
        vrb(f"due on {self.disk.uuid}: {[n for n, d in self.due.items() if d] or 'nothing'}")

    def try_unmount(self):
        if self.sys.time() < self.next_unmount_try:
            return False
        self.set_state("unmounting")
        if self.chan.requests() or self.chan.manual():  # someone arrived meanwhile: serve them next tick
            return False
        if self.disk.is_mounted() and not self.unmount_snapped:
            self.health.snapshot("unmount")
            self.unmount_snapped = True
        uuid = self.disk.uuid
        if self.disk.unmount(power_off=True):
            self.note.clear("unmount")
            self.next_unmount_try = 0
            if self.unmount_failures:  # the warning about the failure was sent: tell when it is over
                wrn(f"backup disk {uuid} is now unmounted and powered off - safe to remove "
                    f"(after {self.unmount_failures} failed attempt(s) since {iso(self.unmount_failed_since)})")
            self.unmount_failures, self.unmount_failed_since = 0, None
            return True
        self.unmount_failures += 1
        if self.unmount_failed_since is None:
            self.unmount_failed_since = self.sys.time()
        self.next_unmount_try = self.sys.time() + self.cfg.retryDelay
        self.note.warn_once("unmount", f"unmounting backup disk failed: {self.disk.error} (retry every {self.cfg.retryDelay}s)")
        return False

    # ---- commands ----
    def handle(self, cmd, requests, key, window):
        op = cmd.get("op", "")
        if op == "unmount":
            if requests:
                self.chan.answer(cmd, False, f"disk still needed by {', '.join(requests)} - nothing changed")
                return
            self.chan.manual_file.unlink(missing_ok=True)
            if cmd.get("later") == "1":
                self.chan.answer(cmd, True, "manual mount ended, disk goes off when maintenance is done")
                return
            self.forced.clear()
            self.stop_tasks("--unmount")
            if window:
                self.suppressed = key
            if not self.disk.is_mounted() and not self.disk.is_open():
                self.chan.answer(cmd, True, "backup disk is not mounted")
            else:
                self.next_unmount_try = 0  # asked explicitly: try now, not after the retry delay
                self.pending_unmount.append(cmd)
        elif op in ("smart", "trim", "balance", "scrub", "fullMaintenance"):
            if not (self.disk.is_mounted() or self.disk.is_open() or self.disk.present_uuid() or self.disk.port_file.exists()):
                self.chan.answer(cmd, False, "no backup disk present")
                return
            self.forced |= {"balance", "trim", "scrub", "smart"} if op == "fullMaintenance" else {op}
            self.chan.answer(cmd, True, f"{op} accepted - see --status")
        else:
            self.chan.answer(cmd, False, f"unknown command '{op}'")

    # ---- one decision ----
    def tick(self):
        t = self.local_now()
        window = self.in_window(t)
        key = self.night_key(t)

        requests = self.chan.requests()
        for task in self.tasks.values():
            if task.poll():  # ended by itself (cancelled runs are handled in Task.cancel)
                if task.forced:
                    self.forced.discard(task.name)
                task.forced = False
                if self.disk.is_mounted():
                    self.due[task.name] = task.due()

        if self.disk.vanished():
            self.unmount_failures, self.unmount_failed_since = 0, None  # removed anyway: nothing to report as safe
            for task in self.tasks.values():
                if task.proc is not None:
                    task.proc.kill()
                    task.proc.wait()
                task.proc, task.forced, task.cancelling = None, False, False
            self.disk.cleanup_vanished()
            self.forced.clear()
            self.due = {}
            self.disk.uuid = None

        mounted = self.disk.is_mounted()
        manual = self.chan.manual()

        reasons = requests + (["manual mount"] if manual else []) + [f"forced {f}" for f in sorted(self.forced)]
        if self.was_window and not window and mounted and reasons:  # automatic maintenance alone just ends now
            wrn(f"maintenance window ended, backup disk still mounted ({', '.join(reasons)}) - not removable")
            if manual:
                wrn(f"backup disk is manually mounted since {manual.get('since', '?')} by {manual.get('by', '?')} - end it with --unmount")
        window_starts = window and self.was_window is False  # not at daemon start (None): a restart is no window start
        self.was_window = window

        for cmd in self.chan.take_commands():
            self.handle(cmd, requests, key, window)
        manual = self.chan.manual()

        holders = requests + (["manual"] if manual else [])
        if holders != self.prev_holders:
            if set(holders) - set(self.prev_holders):
                self.next_mount_try = 0  # newcomers get a fresh attempt
            self.prev_holders = holders

        for name in requests:
            try:
                age_h = (self.sys.time() - float(self.chan.request_info(name).get("created", 0))) / 3600
            except ValueError:
                age_h = 0
            if age_h > self.cfg.requestMaxHours:
                self.note.warn_once(f"oldrequest-{name}", f"request {name} holds the backup disk for {age_h:.0f} h - forgotten? "
                                    "see --status, end it with --release or by ending that process")
        for gone in [k for k in self.note.active if k.startswith("oldrequest-") and k[11:] not in requests]:
            self.note.clear(gone)
        if holders and window_starts and self.suppressed != key and self.held_warned != key:
            self.held_warned = key
            wrn(f"maintenance window started but the backup disk is held by {', '.join(holders)} - maintenance waits")

        # 1) requests and manual mount: disk mounted, maintenance paused
        if holders:
            self.stop_tasks(f"disk requested by {', '.join(holders)}")
            if not mounted and self.try_mount() != Disk.OK:
                return
            self.set_state("mounted", served=holders)
            if self.disk.uuid and self.sys.time() - self.health.last_time(self.disk.uuid) > self.cfg.smartMaxAgeHours * 3600:
                self.health.snapshot("daily")
            return

        # 2) --unmount: maintenance was stopped, turn off - and always answer, also when it fails
        if self.pending_unmount:
            ok = self.try_unmount()
            if ok or self.disk.error:
                for cmd in self.pending_unmount:
                    self.chan.answer(cmd, ok, "backup disk unmounted and powered off - safe to remove" if ok else
                                     f"NOT unmounted: {self.disk.error} - retrying every {self.cfg.retryDelay}s")
                self.pending_unmount = []
                self.set_state("idle" if ok else "error", message="" if ok else self.disk.error)
            return

        # 3) maintenance: forced operations, nightly check, automatic tasks inside the window
        auto = window and self.suppressed != key
        if not auto:
            self.stop_tasks("maintenance window ended", only_auto=True)
        work = self.work(auto, key, t)
        if work:
            if not mounted:
                rc = self.try_mount()
                if rc == Disk.NODISK:
                    self.forced.clear()
                    self.due = {}
                    if auto and key != self.night_done:
                        self.night_done = key
                        self.nightly(present=False)
                    self.set_state("idle", message="no backup disk present")
                    return
                if rc != Disk.OK:
                    return
                mounted = True
                if auto and key != self.night_done:  # the mount snapshot is tonight's check
                    self.night_done = key
                    self.nightly(present=True)
                    return
            if auto and key != self.night_done:
                self.night_done = key
                self.health.snapshot("daily")
                self.nightly(present=True)
                self.evaluate_due()
                return
            if "smart" in self.forced:
                self.health.snapshot("manual")
                self.forced.discard("smart")
            if self.disk.uuid and self.sys.time() - self.health.last_time(self.disk.uuid) > self.cfg.smartMaxAgeHours * 3600:
                self.health.snapshot("daily")
            running = self.running_task()
            if running is None:
                for name in self.work(auto, key, t):
                    if name in self.tasks:
                        task = self.tasks[name]
                        task.forced = name in self.forced
                        task.start()
                        running = task
                        break
            if running is not None:
                self.set_state("maintenance", message=f"{running.name} ({'forced' if running.forced else 'automatic'})")
                return

        # 4) nothing to do: disk off
        if mounted or self.disk.is_open():
            if not self.try_unmount():
                if self.disk.error:
                    self.set_state("error", message=self.disk.error)
                return
        self.set_state("idle")

    def work(self, auto, key, t):
        work = [n for n in ORDER if n in self.forced]
        if "smart" in self.forced:
            work.append("smart")
        if auto:
            if key != self.night_done:
                work.insert(0, "nightly")
            else:
                for name in ORDER:
                    if name in work or not self.due.get(name) or self.tasks[name].retry_at > self.sys.time():
                        continue
                    if name == "trim" and not self.tasks["trim"].running \
                            and self.window_minutes_left(t) < self.cfg.trimNoStartMinutes:
                        continue
                    work.append(name)
        if self.running_task() and self.running_task().name not in work:
            work.append(self.running_task().name)
        return work

    def nightly(self, present):
        if not present:
            seen = read_kv(self.cfg.state / "lastSeen")
            try:
                days = (self.sys.time() - float(seen.get("time", 0))) / 86400
            except ValueError:
                days = float("inf")
            if days >= self.cfg.maxDaysWithoutDisk:
                wrn(f"no backup disk seen for {'ever' if days == float('inf') or days > 10**4 else f'{days:.0f} days'} - no external backup!")
        now = self.sys.time()
        snapshot_dirs = [d for d in (self.cfg.state / "disks").glob("*") if d.is_dir()]
        if present:
            snapshot_dirs.append(self.cfg.meta / "smart")
        deleted = 0
        for d in snapshot_dirs:
            try:
                deleted += thin_snapshots(d, now, self.cfg.keepAllDays, self.cfg.keepDailyDays, self.cfg.keepMonthlyDays)
            except OSError as e:
                self.note.warn_once(f"thin-{d}", f"thinning snapshots in {d} failed: {e}")
        cutoff = now - self.cfg.keepMonthlyDays * 86400
        error_logs = list((self.cfg.state / "disks").glob("*/*_scrub-errors.log"))
        if present:
            error_logs += list((self.cfg.meta / "scrub").glob("*_scrub-errors.log"))
        for f in error_logs:
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                deleted += 1
        vrb(f"nightly thinning: {deleted} files deleted")

    # ---- life cycle ----
    def adopt(self):
        if self.disk.is_open():
            _disk, self.disk.uuid = self.disk.stack()
        if self.disk.is_mounted():
            inf(f"adopting mounted backup disk {self.disk.uuid}")
            mnt = str(self.cfg.mnt)
            if "running" in self.sys.run(["btrfs", "scrub", "status", mnt]).stdout:
                self.sys.run(["btrfs", "scrub", "cancel", mnt])
            if "running" in self.sys.run(["btrfs", "balance", "status", mnt]).stdout:
                self.sys.run(["btrfs", "balance", "cancel", mnt])
            self.evaluate_due()

    def shutdown(self):
        inf("externalHddManager stopping")
        self.stop_tasks("service stopping")
        self.next_unmount_try = 0
        if self.chan.requests() or self.chan.manual():
            wrn("stopping while the backup disk is held, leaving it mounted")
        elif self.disk.is_mounted() or self.disk.is_open():
            self.try_unmount()
        self.set_state("stopped")

    def run(self):
        self.chan.setup()
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        lock = open(self.cfg.run / "daemon.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            err("externalHddManager daemon is already running")
        running = self.cfg.state / "running"
        if running.exists():
            wrn(f"externalHddManager restarted after an unclean exit (last start {read_kv(running).get('since', '?')})")
        write_kv(running, since=iso(self.sys.time()), pid=os.getpid())

        def on_signal(_sig, _frame):
            self.stop = True
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        inf(f"externalHddManager started (window {self.cfg.windowStart}-{self.cfg.windowEnd} {self.cfg.timezone}, "
            f"disks {' '.join(self.cfg.luksUuids)})")
        self.adopt()
        while not self.stop:
            try:
                self.tick()
                self.note.clear("tick")
            except Exception as e:
                traceback.print_exc()
                self.note.warn_once("tick", f"internal error, continuing: {e!r}")
            self.sys.sleep(self.cfg.tick)
        self.shutdown()
        running.unlink(missing_ok=True)


# ============================================================
# command line clients
# ============================================================
INTERPRETERS = {"bash", "sh", "dash", "python3", "python", "perl", "env"}
SHELLS = {"bash", "sh", "dash", "zsh", "fish", "ksh"}


def interactive_shell(sysm, pid):
    '''True for a shell at a prompt: a shell without script or -c command, with a terminal'''
    argv = sysm.proc_cmdline(pid)
    if not argv or os.path.basename(argv[0]).lstrip("-") not in SHELLS:
        return False
    runs_something = any(a == "-c" or not a.startswith("-") for a in argv[1:])
    return not runs_something and bool(sysm.proc_tty(pid))


def caller(sysm, pid=None):
    '''pid, start time and name of the calling process (skipping sudo/su/doas)'''
    pid = pid or os.getppid()
    st = sysm.proc_stat(pid)
    while st and st[0] in ("sudo", "su", "doas") and st[1] > 1:
        pid = st[1]
        st = sysm.proc_stat(pid)
    if st is None:
        return None
    argv = sysm.proc_cmdline(pid)
    name = st[0]
    if argv:
        name = os.path.basename(argv[0])
        if name in INTERPRETERS:
            name = next((os.path.basename(a) for a in argv[1:] if not a.startswith("-")), name)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "unknown"
    return pid, st[2], name


def client_request(cfg, sysm, chan, timeout, pid=None):
    me = caller(sysm, pid)
    if me is None:
        err("cannot identify the calling process")
    pid, start, name = me
    if interactive_shell(sysm, pid):
        err(f"--request is for scripts: from a prompt it would hold the disk until this shell ends (pid {pid}). "
            "Use --hold (until Ctrl+C) or --mount/--unmount.")
    req = f"{name}.{pid}"
    created = sysm.time()
    write_kv(chan.req_dir / req, pid=pid, startTime=start, name=name, created=int(created))
    vrb(f"requested backup disk as {req}, waiting up to {timeout}s")
    deadline = created + timeout
    while sysm.time() < deadline:
        st = chan.read_state()
        if st.get("state") == "mounted" and req in st.get("served", []) and Disk(cfg, sysm, Notifier()).is_mounted():
            inf(f"backup disk mounted at {cfg.mnt}")
            return 0
        if st.get("state") == "error" and st.get("time", 0) >= created - 1 and not st.get("served"):
            (chan.req_dir / req).unlink(missing_ok=True)
            err(f"backup disk unavailable: {st.get('message', '')}")
        sysm.sleep(1)
    (chan.req_dir / req).unlink(missing_ok=True)
    err(f"timeout after {timeout}s waiting for the backup disk (daemon state: {chan.read_state().get('state', 'none')})")


def client_release(sysm, chan, pid=None):
    me = caller(sysm, pid)
    released = []
    for f in chan.req_dir.glob("*"):
        if me and read_kv(f).get("pid") == str(me[0]):
            f.unlink(missing_ok=True)
            released.append(f.name)
    vrb(f"released {', '.join(released) or 'nothing'}")
    return 0


def client_mount(cfg, sysm, chan, timeout):
    created = sysm.time()
    by = os.environ.get("SUDO_USER") or os.environ.get("USER") or "?"
    write_kv(chan.manual_file, since=iso(created), by=by)
    deadline = created + timeout
    while sysm.time() < deadline:
        st = chan.read_state()
        if st.get("state") == "mounted" and "manual" in st.get("served", []):
            inf(f"backup disk mounted at {cfg.mnt} until --unmount")
            return 0
        if st.get("state") == "error" and st.get("time", 0) >= created - 1 and not st.get("served"):
            chan.manual_file.unlink(missing_ok=True)
            err(f"backup disk unavailable: {st.get('message', '')}")
        sysm.sleep(1)
    chan.manual_file.unlink(missing_ok=True)
    err(f"timeout after {timeout}s waiting for the backup disk")


def client_command(chan, op, timeout, **extra):
    ok, message = chan.wait_answer(chan.send(op, **extra), timeout)
    if not ok:
        err(message)
    inf(message)
    return 0


def client_status(cfg, sysm, chan):
    st = chan.read_state()
    alive = chan.daemon_alive()
    print(f"daemon:    {'running' if alive else 'NOT running'} (pid {st.get('pid', '-')})")
    print(f"state:     {st.get('state', '-')} {st.get('message', '')}".rstrip()
          + (f" since {iso(st['time'])}" if st.get("time") else ""))
    print(f"served:    {', '.join(st.get('served', [])) or '-'}")
    reqs = sorted(f for f in chan.req_dir.glob("*") if not f.name.startswith("."))
    print(f"requests:  {'-' if not reqs else ''}")
    for f in reqs:
        kv = read_kv(f)
        try:
            age = sysm.time() - float(kv.get("created", 0))
            since = f"since {iso(kv['created'])} ({int(age // 86400)} d {int(age % 86400 // 3600)} h)"
        except (KeyError, ValueError):
            since = "since ?"
        pid = kv.get("pid", "?")
        proc = sysm.proc_stat(pid) if pid.isdigit() else None
        alive = proc is not None and proc[2] == kv.get("startTime")
        cmd = " ".join(sysm.proc_cmdline(pid))[:80] if alive else "(process gone, dropped at the next daemon tick)"
        print(f"  {f.name:28} {since}  {cmd}  {sysm.proc_tty(pid) if alive else ''}".rstrip())
    manual = chan.manual()
    print(f"manual:    {'since ' + manual.get('since', '?') + ' by ' + manual.get('by', '?') if manual else '-'}")
    print(f"tasks:     {', '.join(f'{k} ({v})' for k, v in st.get('tasks', {}).items()) or '-'}")
    print(f"forced:    {', '.join(st.get('forced', [])) or '-'}")
    disk = Disk(cfg, sysm, Notifier())
    if disk.is_mounted():
        name, uuid = disk.stack()
        print(f"disk:      {uuid} (/dev/{name}) mounted at {cfg.mnt}")
        for marker in ("lastBalance", "lastTrim", "lastScrub", "scrubInProgress", "mounted"):
            kv = read_kv(cfg.meta / marker)
            if kv:
                shown = {k: (iso(v) if k in ("finished", "started") and v.isdigit() else v) for k, v in kv.items()}
                print(f"  {marker + ':':17}{' '.join(f'{k}={v}' for k, v in shown.items())}")
        print("  " + sysm.run(["btrfs", "scrub", "status", str(cfg.mnt)]).stdout.strip().replace("\n", "\n  "))
    else:
        print(f"disk:      not mounted{' (LUKS still open!)' if disk.is_open() else ' - safe to remove if it does not spin'}")
    seen = read_kv(cfg.state / "lastSeen")
    if seen.get("time"):
        print(f"lastSeen:  {iso(seen['time'])} ({seen.get('uuid', '?')})")
    return 0


# ============================================================
# installation
# ============================================================
UNIT_NAME = "externalHddManager.service"
UNIT_PATH = f"/etc/systemd/system/{UNIT_NAME}"
UNIT_TEXT = """# generated by externalHddManager.py --install - changes are overwritten by the next --install
# KillMode=mixed: only the daemon gets SIGTERM, so it can cancel scrub/balance in order (resumable) and power the
# disk off; remaining processes are killed after it exits. TimeoutStopSec covers a balance cancel (finishes the
# current chunk) or a running trim (cannot be cancelled).
[Unit]
Description=externalHddManager - owner of the external backup HDD
After=local-fs.target udisks2.service
Wants=udisks2.service

[Service]
Type=exec
ExecStart={exec_start}
Restart=always
RestartSec=30
KillMode=mixed
TimeoutStopSec=900
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
"""
# command -> Debian package
REQUIRED_TOOLS = {"cryptsetup": "cryptsetup", "btrfs": "btrfs-progs", "smartctl": "smartmontools", "udisksctl": "udisks2",
                  "lsblk": "util-linux", "mountpoint": "util-linux", "fstrim": "util-linux", "chattr": "e2fsprogs",
                  "lsattr": "e2fsprogs", "fuser": "psmisc", "udevadm": "systemd", "journalctl": "systemd",
                  "systemctl": "systemd"}


def unit_text(config_path):
    # the path as called, symlinks NOT resolved: a unit for /scripts/externalHddManager.py follows /scripts to every new
    # deployment, while a resolved path would pin the service to the deployment directory of the --install run
    cmd = [os.path.abspath(__file__), "--daemon"]
    if os.path.realpath(config_path) != os.path.realpath(DEFAULT_CONFIG_FILE):
        cmd += ["--config", os.path.abspath(config_path)]
    return UNIT_TEXT.format(exec_start=shlex.join(cmd))


def systemd_main_pid(sysm):
    r = sysm.run(["systemctl", "show", "-p", "MainPID", "--value", UNIT_NAME])
    return int(r.stdout.strip() or 0) if r.stdout.strip().isdigit() else 0


def install(config_path, sysm):
    '''idempotent: tools, configuration, mount point, systemd unit, start'''
    missing = sorted({pkg for tool, pkg in REQUIRED_TOOLS.items() if not sysm.which(tool)})
    if missing:
        err(f"missing tools, install them first: apt install {' '.join(missing)}")
    inf("required tools present")

    conf = sysm.p(config_path)
    if not conf.exists():
        write_atomic(conf, config_text())
        os.chmod(conf, 0o644)
        inf(f"created {config_path} - set luksUuids there")
    try:
        cfg = Config(conf)
    except ConfigError as e:
        err(f"{config_path} is invalid, not touched: {e}")
    inf(f"configuration {config_path} is valid")

    mnt = sysm.p(cfg.mountPoint)
    mnt.mkdir(parents=True, exist_ok=True)
    if sysm.run(["mountpoint", "-q", cfg.mountPoint]).returncode == 0:
        inf(f"{cfg.mountPoint} is mounted - immutable flag not checked")
    else:
        flags = sysm.run(["lsattr", "-d", cfg.mountPoint]).stdout.split()
        if flags and "i" in flags[0]:
            inf(f"{cfg.mountPoint} is immutable")
        elif any(mnt.iterdir()):
            wrn(f"{cfg.mountPoint} is not empty and not mounted - left mutable, check its content, then: chattr +i {cfg.mountPoint}")
        elif sysm.run(["chattr", "+i", cfg.mountPoint]).returncode == 0:
            inf(f"{cfg.mountPoint} made immutable (nothing can be written there while no disk is mounted)")
        else:
            wrn(f"could not make {cfg.mountPoint} immutable (chattr +i)")

    chan = Channel(cfg, sysm)
    if chan.daemon_alive():
        running_pid = chan.read_state().get("pid")
        if running_pid != systemd_main_pid(sysm):
            err(f"a daemon runs outside systemd (pid {running_pid}, e.g. in screen) - stop it first (Ctrl+C or kill -TERM {running_pid})")

    unit = sysm.p(UNIT_PATH)
    text = unit_text(config_path)
    changed = not unit.exists() or unit.read_text() != text
    if changed:
        write_atomic(unit, text)
        os.chmod(unit, 0o644)
        sysm.run(["systemctl", "daemon-reload"])
        inf(f"wrote {UNIT_PATH}")
    else:
        inf(f"{UNIT_PATH} is up to date")
    if sysm.run(["systemctl", "enable", UNIT_NAME]).returncode:
        err(f"systemctl enable {UNIT_NAME} failed")

    if not cfg.luksUuids:
        inf(f"not started: set luksUuids in {config_path}, then: {os.path.basename(__file__)} --install")
        return 0
    active = sysm.run(["systemctl", "is-active", "--quiet", UNIT_NAME]).returncode == 0
    if active and not changed:
        inf(f"{UNIT_NAME} is running")
        return 0
    action = "restart" if active else "start"
    if sysm.run(["systemctl", action, UNIT_NAME]).returncode:
        err(f"systemctl {action} {UNIT_NAME} failed, see: journalctl -u {UNIT_NAME}")
    sysm.sleep(3)
    if sysm.run(["systemctl", "is-active", "--quiet", UNIT_NAME]).returncode:
        err(f"{UNIT_NAME} did not stay up, see: journalctl -u {UNIT_NAME}")
    inf(f"{UNIT_NAME} {action}ed and running - follow it with: journalctl -u {UNIT_NAME} -f")
    return 0


def uninstall(sysm):
    '''stop and remove the service; configuration, logs and the disk's markers stay'''
    unit = sysm.p(UNIT_PATH)
    if sysm.run(["systemctl", "disable", "--now", UNIT_NAME]).returncode and unit.exists():
        err(f"systemctl disable --now {UNIT_NAME} failed")
    if unit.exists():
        unit.unlink()
        sysm.run(["systemctl", "daemon-reload"])
    inf(f"{UNIT_NAME} stopped and removed; configuration and logs kept")
    return 0


def main(argv=None, sysm=None):
    args = parse_arguments(argv)
    set_verbose(args.verbose)
    if args.printConfig:
        print_config()
        return 0
    try:
        cfg = Config(args.config)
    except ConfigError as e:
        err(f"configuration: {e}")
    sysm = sysm or System()
    if os.geteuid() != 0:
        err("must run as root")
    if args.install:
        return install(args.config, sysm)
    if args.uninstall:
        return uninstall(sysm)
    if not cfg.luksUuids and (args.daemon or args.mount or args.request):
        err(f"luksUuids is not set in {args.config}")
    chan = Channel(cfg, sysm)
    if args.daemon:
        Daemon(cfg, sysm).run()
        return 0
    if args.status:
        return client_status(cfg, sysm, chan)
    if not chan.daemon_alive():
        err("externalHddManager daemon is not running (systemctl status externalHddManager)")
    timeout = args.timeout or cfg.requestTimeout
    if args.request:
        return client_request(cfg, sysm, chan, timeout)
    if args.release:
        return client_release(sysm, chan)
    if args.hold:
        stop = []
        signal.signal(signal.SIGINT, lambda *_: stop.append(1))
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        client_request(cfg, sysm, chan, timeout, pid=os.getpid())
        inf(f"holding {cfg.mnt} - press Ctrl+C to release")
        while not stop:
            sysm.sleep(1)
        return client_release(sysm, chan, pid=os.getpid())
    if args.mount:
        return client_mount(cfg, sysm, chan, timeout)
    if args.unmount:
        return client_command(chan, "unmount", max(timeout, 3600) if not args.later else timeout, later=int(args.later))
    for op in ("smart", "trim", "balance", "scrub", "fullMaintenance"):
        if getattr(args, op):
            return client_command(chan, op, timeout)
    return 1


if __name__ == "__main__":
    sys.exit(main())
