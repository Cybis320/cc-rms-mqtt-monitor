"""Monitor configuration loading.

Configuration is read from a YAML file (see config.example.yaml). Every value
has a sensible default, so a minimal config only needs the broker host. A few
settings can be overridden from the environment for convenience:

    CC_MQTT_BROKER      -> broker.host
    CC_MQTT_PORT        -> broker.port
    CC_MQTT_USERNAME    -> broker.username
    CC_MQTT_PASSWORD    -> broker.password
"""

import binascii
import hashlib
import logging
import os
import socket
import uuid
from dataclasses import dataclass, field, asdict

log = logging.getLogger("cc_mqtt_monitor")

# Where the per-install identity suffix lives (see _instance_suffix).
CLIENT_ID_FILE = "/var/lib/cc-rms-monitor/client_suffix"
# Fallback state dir for an unprivileged service: the unit runs as User=ops and nothing
# created /var/lib/cc-rms-monitor, so every write there failed. That was survivable for
# a marker file but NOT for identity -- see _instance_suffix.
USER_STATE_DIR = "~/.local/state/cc-rms-monitor"


def state_paths(name, env_var=None):
    """Candidate paths for a piece of monitor state, best first.

    An explicit env override wins outright (tests, and a deliberate operator choice).
    Otherwise try the system state dir, then a user-writable one -- because the service
    is unprivileged and the system dir may not exist.
    """
    override = os.environ.get(env_var) if env_var else None
    if override:
        return [override]
    return ["/var/lib/cc-rms-monitor/%s" % name,
            os.path.join(os.path.expanduser(USER_STATE_DIR), name)]


def _machine_suffix():
    """A 6-hex-char id derived from this machine's MAC: unique per box, stable forever,
    and needing no writable disk. Returns None when it cannot be trusted.

    uuid.getnode() invents a RANDOM node id (flagged by the multicast bit) when it can't
    read a real MAC -- which would be unstable across restarts, so reject it. Unlike
    /etc/machine-id, a MAC is not shared by clones of a disk image.
    """
    try:
        node = uuid.getnode()
    except Exception:
        return None
    if node & (1 << 40):                     # multicast bit set -> randomly generated
        return None
    return hashlib.sha256(("cc-rms-monitor:%d" % node).encode("ascii")).hexdigest()[:6]


def _instance_suffix():
    """A short id that is stable for this install and unique across machines.

    Hostnames are NOT unique in this fleet, and two things were keyed on them:

      * the MQTT client id -- and ids are exclusive, so a second client using one
        already in use gets the incumbent kicked off. Four machines that kept the
        default `raspberrypi` evicted each other at ~5 reconnects/second, forever.
      * the HOST topic -- so those same four machines all wrote one retained
        stations/raspberrypi/health, each overwriting the last. Only the newest
        writer was ever visible, hiding host-level disk/OOM/NIC/memory state for
        the other three.

    STABILITY MATTERS AS MUCH AS UNIQUENESS. A suffix that changes per run makes a new
    host topic on every restart, and each abandoned one lingers as a retained record:
    the first rollout of this added 28 orphans in 26 minutes, because the service runs
    unprivileged and /var/lib/cc-rms-monitor did not exist, so the "persist it" step
    silently failed and fell back to random. Hence: persisted value first, then a
    MAC-derived value that needs no disk at all, and random only as a last resort.

    Deliberately NOT /etc/machine-id: the fleet is imaged from a common source, so
    clones share one (the same reason powered-off boxes show "online" in RustDesk).
    """
    paths = state_paths("client_suffix", "CC_CLIENT_ID_FILE")
    for path in paths:
        try:
            with open(path) as fh:
                got = fh.read().strip()
            if got:
                return got
        except (IOError, OSError):
            continue
    suffix = _machine_suffix()
    if suffix is None:
        suffix = binascii.hexlify(os.urandom(3)).decode("ascii")
        log.warning("no stable MAC for the instance id; using a random one. If it also "
                    "cannot be persisted, each restart publishes under a NEW host topic.")
    for path in paths:                       # pin it, so the id survives even if the MAC moves
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "w") as fh:
                fh.write(suffix + "\n")
            return suffix
        except (IOError, OSError):
            continue
    log.warning("could not persist the instance id at any of %s", paths)
    return suffix


try:
    import yaml
except ImportError:  # pragma: no cover - surfaced to the user at runtime
    yaml = None


@dataclass
class BrokerConfig:
    host: str = "mqtt.contrailcast.com"
    # Plaintext 1883 by default: the health feed carries non-sensitive, world-
    # readable telemetry and uses no credentials, so TLS would add a cert-expiry
    # outage mode without protecting anything. Turn TLS on (tls: true, port:
    # 8883) only when you add authentication or transmit sensitive data.
    port: int = 1883
    username: str = None
    password: str = None
    tls: bool = False
    keepalive: int = 60
    client_id_prefix: str = "cc-rms-monitor"
    # Transport: "tcp" (default, port 1883) or "websockets". Normally leave this
    # tcp and rely on auto_fallback below; set it explicitly only to FORCE WSS.
    transport: str = "tcp"
    ws_path: str = "/mqtt"
    # Auto-fallback: if the primary (TCP/1883) connect fails, try these endpoints
    # in order -- so a station behind a firewall connects with NO per-station
    # config. Defaults cover the ports restrictive networks usually leave open:
    # wss/443 (looks like HTTPS) and mqtts/8883 (standard MQTT-over-TLS). TLS here
    # is for firewall traversal, not data secrecy. The first endpoint that works
    # sticks for the session (no re-probing each cycle; a transient primary hiccup
    # doesn't lock a normal station onto a fallback -- it only sticks on success).
    auto_fallback: bool = True
    fallbacks: list = field(default_factory=lambda: [
        {"transport": "websockets", "port": 443, "tls": True, "ws_path": "/mqtt"},
        {"transport": "tcp", "port": 8883, "tls": True},
    ])


@dataclass
class Thresholds:
    # Capture liveness: error if a station that should be capturing produces no
    # output of any kind (FF file or frame image) for this long. Generous on
    # purpose so it rides through camera day/night mode switches, which pause
    # output for a bit while the camera reconfigures.
    output_fresh_error_s: int = 300
    # Settling grace after a capture process (re)starts, before its stale-output
    # age may count as a stall. A freshly restarted station's newest FF/frame on
    # disk is from BEFORE the restart, so its age spans the whole downtime -- for
    # the tail of a staggered GRMSUpdater restart that is well past
    # output_fresh_error_s the instant capture comes back. The effective grace is
    # this PLUS the station's capture_wait_seconds (RMS's pre-capture sleep), and
    # it is measured from each station's OWN process start, so it rides through
    # the stagger regardless of time of day or how long the updater ran.
    capture_restart_grace_s: int = 300
    # A non-continuous station counts as "capturing" only while its latest
    # captured directory was written within this window (tells a real stall
    # from normal daytime idle, without predicting the sun).
    capture_active_window_s: int = 3600
    # Grace period after a capture dir appears before missing detection output
    # (FTPdetectinfo / CALSTARS) is treated as a stalled-pipeline problem.
    detection_grace_s: int = 1800
    # Grace after a frame session before a missing timelapse mp4 is flagged.
    # Generous: encoding can take a long time on weak multicam machines.
    timelapse_grace_s: int = 3600
    # Max time a frame-saving station may go without ANY new timelapse mp4
    # before flagging (catches timelapses that never run at all, incl. polar).
    # Must exceed the longest normal gap between sessions (~a day).
    timelapse_max_age_s: int = 108000   # 30 h
    disk_free_warn_gb: float = 20.0
    disk_free_error_gb: float = 5.0
    # RMS queues ~4 archives per camera per night and drains them same-morning,
    # so the queue is normally 0. Backlog grows ~4/night when uploads fail; 10
    # catches that within ~2 nights while clearing the normal morning transient.
    upload_queue_warn: int = 10
    clock_error_warn_ms: float = 100.0
    # WARNING-level log lines in the scanned tail before flagging (degraded).
    # RMS warnings are rare (~a few per multi-hour log), so 1 = alert on any.
    log_warning_warn: int = 1
    # Dropped frames in the last 10 min. NOTE this is no longer an ALERT threshold
    # (it fired on the normal occasional blip that essentially every station has --
    # ~62 drop alerts/day of mostly-noise). It's kept only as the floor for drop-
    # cause ATTRIBUTION (classify_drops): below it, don't bother explaining a blip.
    dropped_frames_warn: int = 10
    # Drop alerting is a UNIVERSAL quality standard on RMS's per-night
    # dropped_frame_rate (%, from observation_summary.json) -- frame-rate-normalized,
    # so one number means the same on any station. A healthy station drops well
    # under this over a whole night; alert once/night above it (also feeds the
    # weekly operator digest). Measured fleet distribution: ~60% of stations < 0.5%,
    # a moderate 1-3% cluster, and a bad tail (some 20-54%).
    dropped_frame_rate_warn_pct: float = 3.0
    # Catastrophic LIVE guard: a stream dumping frames RIGHT NOW (mid-night camera/
    # link failure) still pages immediately, before the nightly summary. Raw count
    # over 10 min because the monitor has no fps to compute a live % -- 3000/10min is
    # ~20% at the common 25 fps and unambiguously catastrophic at any lower rate.
    dropped_frames_catastrophic: int = 3000
    # UDP receive-buffer overflow rate (RcvbufErrors/min, host-wide) to warn
    # ABOVE. Only evaluated when a station uses protocol: udp; alerts on the
    # growth RATE (the raw counter only climbs / resets at boot), not the total.
    # Default 0 = alert on ANY increase (max sensitivity for the initial data-
    # gathering phase); raise it (e.g. 60) once the per-host noise floor is known.
    udp_rcvbuf_errors_per_min_warn: float = 0.0
    # Memory pressure (PSI, /proc/pressure/memory) -- the pre-OOM signal, scale-
    # independent (a stall %, identical meaning on a 2 GB Pi and a 32 GB box), so
    # it replaces the old absolute MemAvailable thresholds. `full avg10` % to
    # warn ABOVE (onset); sustained `full avg60` % to error ABOVE (OOM risk).
    mem_psi_full_avg10_warn: float = 10.0
    mem_psi_full_avg60_error: float = 10.0
    # MemAvailable at or above this % of RAM means a PSI stall is page-cache reclaim
    # under heavy disk reads, not a shortage: no OOM-risk alert (see evaluate_host).
    mem_available_plentiful_pct: float = 25.0
    # OOM severity gradient (see evaluate_host): an OOM within this window is a FRESH
    # crisis (error for a python/RMS victim); older-but-still-this-boot downgrades to a
    # DEGRADED "reboot to recover" advisory that persists until the box is actually
    # rebooted. The CLEAR condition is a reboot (oom_last_age_s > uptime), NOT this timer
    # -- because capture can be "up" yet degraded after an OOM, so only a reboot proves
    # the box is clean. This value is just the error->advisory transition.
    oom_recent_s: int = 900             # 15 min
    # How long after an unclean shutdown (power cut / hard reset, judged at boot from
    # the boot marker) the host record keeps the advisory. The last_shutdown field
    # itself stays for the whole boot; only the alert ages out.
    unclean_shutdown_recent_s: int = 86400   # 24 h

    # --- Dropped-frame attribution (classify_drops) ----------------------
    # These set when a signal is "hot" for the elimination logic that pins a
    # dropped-frame burst on a cause. They gate attribution text, and which
    # causes are host-explained vs. worth an on-demand probe -- not severity.
    # Appsink buffer-fill SPIKE (%): the consumer briefly falling behind is the
    # signature of CPU/I-O back-pressure. We use the recent MAX, not the value at
    # the drop line (which has usually recovered to baseline by then). On a Pi,
    # CPU is always high, so the buffer spike -- not CPU% -- is what tells
    # "running hard" from "dropping". CPU/iowait are kept only as context.
    buffer_fill_spike_pct: float = 30.0
    # (Host CPU busy%/iowait% are collected as published CONTEXT only -- there is
    # no CPU/iowait alert: on these boxes heavy processing legitimately spikes
    # both, so "busy" isn't actionable. Real disk trouble is caught by the
    # kernel-log disk_errors check instead, which doesn't fire on a slow card.)
    # NIC RX error and IP-reassembly growth rates (per min) that implicate the
    # wire/NIC or fragmentation. 0 = any increase counts (like udp_rcvbuf).
    nic_rx_errors_per_min_warn: float = 0.0
    ip_reasm_fails_per_min_warn: float = 0.0
    # What the camera-facing wired NIC(s) must have negotiated (Mb/s, from
    # /sys/class/net/<if>/speed). "auto" (default) judges each link against what
    # its LINK PARTNER advertised (ethtool): a gigabit switch port offering
    # 1000baseT while the link sits at 100 (or 10) is a damaged cable, bad
    # crimp/patch panel, flaky port or failed auto-neg -- the physical faults the
    # error counters only show once packets are actually lost -- whereas a camera
    # cabled straight to the host or a Fast-Ethernet switch offers 100 at most, so
    # 100 there is right and stays quiet. No topology knowledge needed. When the
    # advertisement can't be read (no ethtool, driver doesn't report it) auto is
    # silent. A number is a hard floor instead (e.g. 1000 on a box known to sit
    # on a gigabit switch, 100 on a Pi 3); 0 disables. Half duplex always fires.
    nic_link_speed_min_mbps: object = "auto"   # "auto" | Mb/s floor | 0
    # Decoder-error / pipeline-reconnect counts in the scanned log tail that mark
    # in-pipeline corruption (the symptom of packets lost upstream of decode).
    decoder_errors_warn: int = 1
    pipeline_reconnects_warn: int = 3
    # On-demand probe: ping packet-loss% to the camera that confirms link loss.
    ping_loss_warn_pct: float = 1.0
    # Adaptive escalation: when drops are unexplained-on-host, run a heavy probe
    # at most this often per station, backing off (doubling) up to the max while
    # the camera stays bad -- so a persistently-bad stream is never re-hammered.
    probe_min_interval_s: int = 600
    probe_max_interval_s: int = 3600
    # Camera-unreachable standby: how long a station must be BOTH stalled AND
    # failing to answer a ping before the monitor collapses its record to a single
    # "camera not pingable" root cause (suppressing the downstream cascade) and
    # drops it to cheap-ping-only cycles. Transient outages inside this window
    # still alert normally (capture_stalled/capture_down).
    camera_unreachable_grace_s: int = 300


@dataclass
class Config:
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    thresholds: Thresholds = field(default_factory=Thresholds)

    # Where multicam per-station RMS configs live; each <dir>/*/.config defines a
    # station. If empty, we fall back to the single-cam config in rms_dir.
    stations_dir: str = "~/source/Stations"
    # Single-cam install: the RMS checkout whose own .config IS the station.
    # On a multicam box this same file is only the template, so it is ignored
    # whenever stations_dir yields at least one station.
    rms_dir: str = "~/source/RMS"

    # Topic layout. Plain state is published to "<topic_prefix>/<station>/health".
    # The contrailcast broker ACL only permits the "stations/#" namespace, so
    # everything (state + host status/LWT) must live under it.
    topic_prefix: str = "stations"

    interval_seconds: int = 60
    # Number of trailing log lines scanned per station per cycle (memory cap).
    log_tail_lines: int = 4000
    # Time window for the log-scan alerts (log_fatal / log_warning / watchdog /
    # decoder / reconnect): only matches whose log timestamp is within this many
    # seconds of now are counted, so those alerts clear a FIXED time after the
    # last occurrence -- not "once the offending line scrolls out of the N-line
    # tail", which varies with how fast each station logs. 0 disables the window
    # (revert to line-count clearing).
    log_window_s: int = 7200   # 120 min

    # Maintenance detection: mark records "expected disruption" so the bridge
    # suppresses alerts for them. Host just rebooted (uptime below this), or an
    # RMS updater process is actually running. Self-healing: a lingering lock/
    # flag file never implies maintenance on its own and is cleaned up.
    boot_grace_s: int = 600
    # Sane RMS-update window: an updater process or lock older than this is
    # treated as stale (a real update completes well within 15 min).
    maintenance_file_max_age_s: int = 900
    maintenance_file: str = None          # optional GRMSUpdater lock to clean up
    # Identifier for this host (defaults to the system hostname).
    host_name: str = None

    # Globally unique identity for THIS install: host_name plus a persisted suffix.
    # host_name is the human label; host_uid is the key -- what the host topic is
    # named and what station records point at. They differ only because hostnames
    # collide (see _instance_suffix). Derived in __post_init__; never configured.
    host_uid: str = None

    # Explicit subscription-group override (the installer's choice). When set, it
    # applies to every station on this host; when null, each station uses its own
    # RMS `camera_group_name`. Published as `group` (+ a slugified `group_slug`).
    group: str = None

    # Health checks to silence, by key (see health.CHECK_KEYS). Empty = all on.
    disabled_checks: list = field(default_factory=list)

    # Let the monitor self-escalate to a heavy on-demand probe (ffprobe keyframe
    # peak + ping loss) when a station drops frames the cheap host signals can't
    # explain. Off => only the manual `--diagnose` runs the heavy probes. The
    # probe is still rate-limited/backed-off per station (see thresholds).
    enable_adaptive_probe: bool = True

    # Extra regex patterns of WARNING-level log lines to NOT alert on, added to
    # the built-in benign defaults (ExtractStars star-cap, numpy/scipy warnings,
    # observation-summary lock race). See collect._DEFAULT_WARNING_IGNORE.
    log_warning_ignore: list = field(default_factory=list)

    def __post_init__(self):
        if not self.host_name:
            self.host_name = socket.gethostname()
        # ALWAYS recomputed, never preserved: load_config constructs Config() first (so
        # host_name falls back to the machine hostname) and only then applies the YAML,
        # calling __post_init__ again. Keeping an existing value there froze the uid to
        # the machine hostname and ignored the configured host_name -- the renamed host
        # WSU_Lind published as `ProCamSFF14-0a3fe4`, resurrecting the very name the
        # operator had renamed away from, and putting a private machine name in a topic.
        self.host_uid = "%s-%s" % (self.host_name, _instance_suffix())
        self.stations_dir = os.path.expanduser(self.stations_dir)
        self.rms_dir = os.path.expanduser(self.rms_dir)

    def as_dict(self):
        return asdict(self)


def _coerce(dataclass_obj, data):
    """Apply a dict of overrides onto a dataclass instance, ignoring unknowns."""
    for key, value in (data or {}).items():
        if hasattr(dataclass_obj, key):
            setattr(dataclass_obj, key, value)


def load_config(path=None):
    """Load configuration from a YAML file, or return defaults if path is None."""
    data = {}
    if path:
        if yaml is None:
            raise RuntimeError(
                "PyYAML is required to read a config file. Install it with "
                "'pip install pyyaml', or run without --config to use defaults."
            )
        with open(os.path.expanduser(path)) as fh:
            data = yaml.safe_load(fh) or {}

    broker = BrokerConfig()
    _coerce(broker, data.pop("broker", {}))

    thresholds = Thresholds()
    _coerce(thresholds, data.pop("thresholds", {}))

    cfg = Config(broker=broker, thresholds=thresholds)
    _coerce(cfg, data)

    # Environment overrides (handy for systemd drop-ins / containers).
    cfg.broker.host = os.environ.get("CC_MQTT_BROKER", cfg.broker.host)
    if os.environ.get("CC_MQTT_PORT"):
        cfg.broker.port = int(os.environ["CC_MQTT_PORT"])
    cfg.broker.username = os.environ.get("CC_MQTT_USERNAME", cfg.broker.username)
    cfg.broker.password = os.environ.get("CC_MQTT_PASSWORD", cfg.broker.password)

    cfg.__post_init__()
    return cfg


# Fields bound into the live MQTT connection / retained-topic identity. Changing
# them can't take effect without reconnecting (broker) or would orphan the old
# retained topic (host_name / topic_prefix), so the mtime hot-reload leaves them
# pinned to the startup values -- a restart is required to apply a change.
_RELOAD_PINNED = ("broker", "host_name", "topic_prefix")


def reload_config(current, path):
    """Re-read `path` for a live config swap and return (config, pinned_changed).

    Every field EXCEPT the connection/identity ones (`_RELOAD_PINNED`) is taken
    from the file, so thresholds / group / disabled_checks / etc. update on the
    next cycle with no restart. The pinned fields are forced back to `current`'s
    running values; `pinned_changed` lists any whose file value differs (so the
    caller can log that a restart is needed). On any read/parse error the current
    config is returned unchanged with `pinned_changed=None`, so a half-written
    save never disrupts the loop."""
    try:
        fresh = load_config(path)
    except Exception:
        return current, None
    pinned_changed = [f for f in _RELOAD_PINNED
                      if getattr(fresh, f) != getattr(current, f)]
    for f in _RELOAD_PINNED:
        setattr(fresh, f, getattr(current, f))
    return fresh, pinned_changed
