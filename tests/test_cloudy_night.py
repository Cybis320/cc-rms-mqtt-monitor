"""An overcast night is the weather, not a fault.

Two alerts came from cloudy nights (a week of live alerts, checked against each
station's own star counts): a traceback RMS had caught and logged at DEBUG, raised as
log_fatal, and "No FF entries in CALSTARS", raised as log_warning.

Runs under pytest, or standalone: `python tests/test_cloudy_night.py`.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cc_mqtt_monitor import collect                        # noqa: E402

CAUGHT = ("2026/12/26 07:17:02-DEBUG-Reprocess-line:280 - ['Traceback (most recent call "
          "last):\\n', '  File \"/home/pi/source/RMS/RMS/Reprocess.py\", line 277, in "
          "processNight\\n', \"IndexError: list index out of range\\n\"]")
EMPTY = ("2026/12/26 07:07:44-WARNING-ApplyRecalibrate-line:735 - "
         "No FF entries in CALSTARS - skipping recalibration")


class _Station(object):
    station_id = "XX0001"
    media_backend = "gst"

    def __init__(self, d):
        self.log_path = d


def _station_metrics(lines):
    """What collect_station derives from the log, for the fields under test."""
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "log_XX0001_20261226_000000_000.log"), "w") as fh:
            fh.write("\n".join(lines) + "\n")
        station = _Station(d)
        metrics = collect.collect_logs(station, 5000)
        metrics.update(collect.collect_capture_events(station))
        collect._fold_calstars_empty(metrics)
        return metrics


def _stars(n, minute):
    return ("2026/12/26 02:%02d:00-INFO-DetectStarsAndMeteors-line:310 - Detected stars: %d"
            % (minute, n))


# --- caught tracebacks ----------------------------------------------------

def test_traceback_caught_and_logged_at_debug_is_not_fatal():
    assert collect._fatal_match(CAUGHT) is None
    assert _station_metrics([CAUGHT])["fatal_error_count"] == 0


def test_uncaught_traceback_is_still_fatal():
    bare = ["Traceback (most recent call last):",
            '  File "/home/pi/source/RMS/RMS/StartCapture.py", line 900, in <module>',
            "AttributeError: 'NoneType' object has no attribute 'ncols'"]
    m = _station_metrics(bare)
    assert m["fatal_error_count"] == 1 and "ncols" in m["last_error"]
    # logged through RMS's logger at any level but DEBUG, it still counts
    for level in ("INFO", "ERROR", "CRITICAL"):
        assert collect._fatal_match(CAUGHT.replace("-DEBUG-", "-%s-" % level)) is not None


def test_caught_import_or_memory_error_is_still_fatal():
    for exc in ("ImportError: libfoo.so: cannot open shared object file",
                "ModuleNotFoundError: No module named 'cv2'", "MemoryError"):
        assert collect._fatal_match(CAUGHT.replace("IndexError: list index out of range", exc))


# --- empty CALSTARS -------------------------------------------------------

def test_empty_calstars_after_an_overcast_night_is_not_a_warning():
    m = _station_metrics([_stars(0, 1), _stars(3, 2), _stars(0, 3), EMPTY])
    assert m["calstars_empty_count"] == 1 and m["calstars_empty_stars_max"] == 3
    assert m["warning_count"] == 0 and m["last_warning"] is None


def test_empty_calstars_after_a_starry_night_still_warns():
    m = _station_metrics([_stars(0, 1), _stars(140, 2), _stars(90, 3), EMPTY])
    assert m["calstars_empty_stars_max"] == 140
    assert m["warning_count"] == 1 and "No FF entries in CALSTARS" in m["last_warning"]


def test_a_field_too_rich_to_count_is_not_overcast():
    overflow = ("2026/12/26 02:01:00-WARNING-ExtractStars-line:90 - "
                "Too many candidate stars to process! 920/800")
    m = _station_metrics([overflow, _stars(0, 1), EMPTY])
    assert m["calstars_empty_stars_max"] == 800 and m["warning_count"] == 1


def test_no_star_count_before_the_warning_still_warns():
    assert _station_metrics([EMPTY])["warning_count"] == 1


def test_only_the_night_just_processed_counts():
    # a clear night, its processing ends, then an overcast night
    lines = [_stars(150, 1), "2026/12/25 07:30:00-INFO-StartCapture-line:1 - Next start time: x",
             _stars(0, 2), _stars(2, 3), EMPTY]
    m = _station_metrics(lines)
    assert m["calstars_empty_stars_max"] == 2 and m["warning_count"] == 0


def test_other_warnings_are_untouched():
    other = "2026/12/26 07:08:00-WARNING-UploadManager-line:5 - Agent authentication failed."
    m = _station_metrics([_stars(0, 1), EMPTY, other])
    assert m["warning_count"] == 1 and "Agent authentication" in m["last_warning"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
