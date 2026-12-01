"""The conversion pipeline: a recording in, a MIDI file for your piano out.

Modes
  piano    Solo piano recording. transkun on the whole recording.
  arrange  Piano version of any song. Drums removed with demucs, then transkun.
  band     Separate instruments. demucs stems: vocals become the melody,
           "other" becomes chords, bass and drums get their own parts.

Every setting here was chosen by scoring against songs with known notes
(see tests/). Every file is read back and checked before it is kept.
"""
import gc
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import soundfile as sf

import extremes
import midi_export as mx
import postproc
import sources
import timing
import usb

SR = 44100
MAX_SECONDS = sources.MAX_SONG_SECONDS
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FLUIDSYNTH = shutil.which("fluidsynth") or "/opt/homebrew/bin/fluidsynth"
APPLE_GM = "/System/Library/Components/CoreAudio.component/Contents/Resources/gs_instruments.dls"
FALLBACK_SF = "/opt/homebrew/share/fluid-synth/sf2/VintageDreamsWaves-v2.sf2"

MODES = {
    "auto": "Automatic (picks solo piano or piano version)",
    "arrange": "Piano version of any song",
    "piano": "Solo piano recording",
    "band": "Full band (separate instruments)",
}
MELODY_PROGRAMS = {0: "Piano", 73: "Flute", 65: "Alto Sax", 40: "Violin", 52: "Choir", 11: "Vibraphone", 80: "Synth Lead"}
HAND_SPLIT = 60                   # middle C: below goes to the left-hand part
STEM_GATE = 0.05                  # a stem this much quieter than the song is treated as absent
# Piano version: the piano model ignores singing, so the sung melody is transcribed separately and
# added to the right hand. On real songs this lifted the pitch match from 0.65 to 0.79 (Someone You
# Loved) and 0.53 to 0.65 (Wonderwall), and left songs without vocals unchanged. Also feeding the
# vocals to the piano model made Wonderwall worse (0.54), so they stay out of it.
KEEP_VOCALS_IN_PIANO = False

# Seconds of work per second of audio on an M1, measured; used for progress and ETA.
SPEED = {"demucs": 0.55, "transkun": 0.5, "basic_pitch": 0.06, "drums": 0.05}


class Cancelled(Exception):
    pass


class UserError(Exception):
    """A problem to show the user in plain words."""


@dataclass
class Job:
    title: str
    mode: str
    source: str                           # "youtube" or "upload"
    video_id: str = None
    upload_path: str = None
    duration_hint: float = None
    limit_seconds: float = None          # make only the first part of a long recording
    downloader_retried: bool = False     # tried once more after updating the downloader
    listen_twice: bool = False           # a second pass for notes between the model's chunks
    melody_program: int = 73
    split_hands: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    status: str = "queued"                # queued, running, done, error, cancelled
    stage: str = "Waiting"
    progress: float = 0.0
    eta: float = None
    error: str = None
    result: dict = None
    cancelled: bool = False
    created: float = field(default_factory=time.time)
    # Batch to flash drive: copied there when done, numbered in the order songs were added.
    send_to_drive: bool = False
    drive_path: str = None
    drive_folder: str = None
    drive_status: str = None              # None, "waiting", "sent", or why it could not be copied
    drive_file: str = None

    def public(self):
        return {k: getattr(self, k) for k in ("id", "title", "mode", "source", "status", "stage", "progress",
                                               "eta", "error", "result", "created", "melody_program", "split_hands",
                                               "send_to_drive", "drive_folder", "drive_status", "drive_file")}


class Models:
    """Loaded once and kept, so only the first song pays the load time."""

    def __init__(self):
        self.lock = threading.Lock()
        self._tk = self._dm = self._bp = None
        self.ready = False
        self.error = None
        self.state = "loading"           # loading, ready or error

    def transkun(self):
        with self.lock:
            if self._tk is None:
                import moduleconf
                import torch
                import transkun
                d = os.path.dirname(transkun.__file__)
                cm = moduleconf.parseFromFile(os.path.join(d, "pretrained", "2.0.conf"))
                model = cm["Model"].module.TransKun(conf=cm["Model"].config)
                ck = torch.load(os.path.join(d, "pretrained", "2.0.pt"), map_location="cpu", weights_only=False)
                res = model.load_state_dict(ck["best_state_dict"] if "best_state_dict" in ck else ck["state_dict"], strict=False)
                if res.missing_keys:
                    raise RuntimeError(f"piano model is incomplete ({len(res.missing_keys)} missing weights)")
                self._tk = model.eval()
            return self._tk

    def demucs(self):
        with self.lock:
            if self._dm is None:
                from demucs.pretrained import get_model
                self._dm = get_model("htdemucs").eval()
            return self._dm

    def basic_pitch(self):
        with self.lock:
            if self._bp is None:
                from basic_pitch import ICASSP_2022_MODEL_PATH
                from basic_pitch.inference import Model
                self._bp = Model(ICASSP_2022_MODEL_PATH)
            return self._bp

    def warm_up(self):
        self.state = "loading"
        try:
            self.transkun()
            self.demucs()
            self.basic_pitch()
            self.ready, self.error, self.state = True, None, "ready"
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            self.state = "error"


MODELS = Models()
MODELS_CHECKED = threading.Event()


# ---------- every song is made in its own process ----------
# When the process ends, macOS gets every byte of its memory back. Freeing the models inside a
# long-running process returned anywhere from a third to all of it (measured), which on an 8 GB
# Mac means swap and a shrinking disk. It also means a crash in the AI libraries cannot take the
# app down, and Cancel can stop a song at once.

JOB_FIELDS = ("id", "title", "mode", "source", "video_id", "upload_path", "duration_hint",
              "limit_seconds", "listen_twice",
              "melody_program", "split_hands", "send_to_drive")
CANCEL_GRACE_S = 3


class ChildFailed(Exception):
    """The song's process failed. .details holds its traceback for the error log."""

    def __init__(self, message, details=""):
        super().__init__(message)
        self.details = details


def _child_song(fields, work_root, lib_dir, q, cancel_evt, parent_pid):
    import warnings
    warnings.filterwarnings("ignore")
    job = Job(**fields)

    def watch():
        while True:
            if cancel_evt.wait(1.0):
                job.cancelled = True
                return
            if os.getppid() != parent_pid:           # the app was closed: stop quietly
                os._exit(1)

    threading.Thread(target=watch, daemon=True).start()
    try:
        result = process(job, work_root, lib_dir, lambda j: q.put(("progress", j.stage, j.progress, j.eta)))
        q.put(("done", result))
    except Cancelled:
        q.put(("cancelled",))
    except UserError as e:
        q.put(("user_error", str(e)))
    except MemoryError:
        q.put(("memory",))
    except BaseException as e:  # noqa: BLE001
        import traceback
        q.put(("error", f"{type(e).__name__}: {e}", traceback.format_exc()))


def run_in_child(job, work_root, lib_dir):
    """Make one song in a fresh process, mirroring its progress onto `job`. Same results and
    errors as process()."""
    import multiprocessing as mp
    import queue as queue_mod
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    cancel_evt = ctx.Event()
    fields = {k: getattr(job, k) for k in JOB_FIELDS}
    proc = ctx.Process(target=_child_song, args=(fields, str(work_root), str(lib_dir), q, cancel_evt, os.getpid()),
                       daemon=True)
    proc.start()
    outcome, cancel_at = None, None
    try:
        while outcome is None:
            if job.cancelled and cancel_at is None:
                cancel_evt.set()
                cancel_at = time.time()
            if cancel_at and time.time() - cancel_at > CANCEL_GRACE_S and proc.is_alive():
                proc.kill()                           # stuck inside a long model call: end it
                outcome = ("cancelled",)
                break
            try:
                msg = q.get(timeout=0.5)
            except queue_mod.Empty:
                if proc.is_alive():
                    continue
                try:
                    msg = q.get(timeout=1.0)
                except queue_mod.Empty:
                    outcome = ("cancelled",) if cancel_at else ("crashed", proc.exitcode)
                    break
            if msg[0] == "progress":
                job.stage = msg[1]
                job.progress = max(job.progress, msg[2])
                job.eta = msg[3]
            else:
                outcome = msg
    finally:
        proc.join(timeout=10)
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=5)
        q.close()
        shutil.rmtree(Path(work_root) / job.id, ignore_errors=True)
    kind = outcome[0]
    if kind == "done":
        return outcome[1]
    if kind == "cancelled":
        raise Cancelled()
    if kind == "user_error":
        raise UserError(outcome[1])
    if kind == "memory":
        raise MemoryError()
    if kind == "crashed":
        if outcome[1] == -9:                          # macOS ends processes when memory runs out
            raise UserError("Your Mac ran out of memory while making this song. Close other apps "
                            "(browsers with many tabs use a lot) and try again.")
        raise ChildFailed(f"the song's process stopped unexpectedly (exit code {outcome[1]})")
    # A full disk surfaces as nonsense like "LibsndfileError: System error", which tells
    # nobody anything. Two signals have to agree: what the error said, or how much room is
    # actually left where the song was being made.
    text = str(outcome[1]).lower()
    out_of_space = ("no space left" in text or "errno 28" in text
                    or ("system error" in text and shutil.disk_usage(work_root).free < 500 * 1024 * 1024))
    if out_of_space:
        free = shutil.disk_usage(work_root).free
        raise UserError(f"Your Mac ran out of space while making this song ({free / 1e9:.1f} GB left). "
                        f"Free some up and try again. Restarting usually returns several GB, because "
                        f"macOS keeps memory on the disk.")
    raise ChildFailed(outcome[1], outcome[2])


def _child_check(q):
    import warnings
    warnings.filterwarnings("ignore")
    MODELS.warm_up()
    q.put((MODELS.ready, MODELS.error))


def check_models_in_child(timeout=900):
    """Load every model once in a throwaway process. Proves they are installed (and downloads the
    separation model the very first time) without the app keeping their memory."""
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    proc = ctx.Process(target=_child_check, args=(q,), daemon=True)
    MODELS.state = "loading"
    proc.start()
    result = (False, None)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            result = q.get(timeout=1.0)
            break
        except Exception:  # noqa: BLE001
            if not proc.is_alive():
                result = (False, f"the model check stopped (exit code {proc.exitcode})")
                break
    proc.join(timeout=10)
    if proc.is_alive():
        proc.kill()
    ok, err = result
    MODELS.ready, MODELS.error = bool(ok), (None if ok else (err or "the model check timed out"))
    MODELS.state = "ready" if ok else "error"
    MODELS_CHECKED.set()


class Progress:
    """Stages with expected times, corrected by how long they really take on this Mac.

    The time left is the real remainder of this step plus every step still to come, not a guess
    from how full the bar looks. Steps the plan did not know about (a second listen for the very
    low or very high keys) are added as they happen, so the countdown accounts for them instead of
    stalling at the end."""

    def __init__(self, job, stages, on_update):
        self.job, self.on_update = job, on_update
        self.stages = list(stages)                            # (key, label, expected_seconds)
        self.total = sum(s[2] for s in self.stages) or 1.0
        self.done_weight = 0.0
        self.index = -1
        self.cur = None
        self.frac = 0.0
        self.t0 = time.time()
        self.stage_t0 = time.time()
        self.measured = []                                    # (key, actual, expected), for next time
        self._just_moved = False
        self._stop = threading.Event()
        self._tick = threading.Thread(target=self._ticker, daemon=True)
        self._tick.start()

    def _ticker(self):
        while not self._stop.wait(0.5):
            if self.cur and self.cur[3]:                      # no progress of its own: use the clock
                est = max(self.cur[2], 0.1)
                self.frac = max(self.frac, min(0.98, (time.time() - self.stage_t0) / est))
            self._push()

    def _push(self):
        if not self.cur:
            return
        p = (self.done_weight + self.frac * self.cur[2]) / self.total
        # Re-planning with the real song length can shift the weights; the bar must never go backwards.
        p = max(self.job.progress, min(0.99, p))
        self.job.progress = round(p, 3)

        in_stage = time.time() - self.stage_t0

        # How far off the plan this song is running so far. Measured against planned time that has
        # actually been used, so it means something from the first step onwards.
        planned_so_far = self.done_weight + min(in_stage, self.cur[2])
        drift = 1.0
        if planned_so_far > 5:
            drift = min(2.5, max(0.5, (time.time() - self.t0) / planned_so_far))

        # The step we are in is expected to take its planned time stretched by that drift. Without
        # this, an overrunning step reads as "no time left here" the moment it passes its plan, and
        # the countdown stays wrong for as long as the step keeps running.
        expected_here = self.cur[2] * drift
        left_here = max(0.0, expected_here - in_stage)
        later = sum(st[2] for st in self.stages[self.index + 1:]) * drift
        left = left_here + later

        # Count down steadily: creep past small wobbles, but correct at once when the estimate is
        # genuinely out, because holding on to a number that is wrong is worse than moving it.
        before = self.job.eta
        if before is not None and not self._just_moved and left > before:
            if left - before <= max(5.0, before * 0.15):
                left = before + 1
        self._just_moved = False
        self.job.eta = round(max(0.0, left))
        self.on_update(self.job)

    def _finish_current(self):
        if self.cur:
            self.measured.append((self.cur[0], time.time() - self.stage_t0, self.cur[2]))
            self.done_weight += self.cur[2]

    def start(self, key, timer=True):
        if self.job.cancelled:
            raise Cancelled()
        found = next(((i, st) for i, st in enumerate(self.stages) if st[0] == key), None)
        if found is None:
            # A step nobody planned a weight for. Show what it is doing and leave the bar where it
            # is, rather than failing the whole song.
            self.job.stage = key
            self._push()
            return
        self._finish_current()
        self.index, s = found
        self.cur = (s[0], s[1], s[2], timer)
        self.frac = 0.0
        self.stage_t0 = time.time()
        self.job.stage = s[1]
        self._just_moved = True
        self._push()

    def add_stage(self, key, label, seconds):
        """Something extra is about to happen that the plan did not include. Make room for it."""
        if any(st[0] == key for st in self.stages):
            return
        at = self.index + 1
        self.stages.insert(at, (key, label, max(0.5, seconds * timing.correction(key))))
        self.total = sum(st[2] for st in self.stages) or 1.0
        self.start(key, timer=True)

    def set(self, frac, how=None):
        # `how` carries bytes, speed and time left when the downloader knows them. A download
        # that is slow but alive looks exactly like a stuck app unless the numbers move where
        # they can be seen, so they are put on the stage line the page already shows.
        if how and self.cur:
            bits = []
            total, got = how.get("total") or 0, how.get("bytes") or 0
            if total:
                bits.append(f"{got / 1e6:.1f} of {total / 1e6:.1f} MB")
            speed = how.get("speed") or 0
            if speed:
                bits.append(f"{speed / 1e3:.0f} KB/s" if speed < 1e6 else f"{speed / 1e6:.1f} MB/s")
            left = how.get("eta")
            if left and left > 20:
                bits.append(f"about {left // 60} min left" if left >= 90 else f"{left}s left")
            if bits:
                self.job.stage = f"{self.cur[1]} \u00b7 " + " \u00b7 ".join(bits)
        self.frac = max(self.frac, min(1.0, frac))
        self._push()

    def stop(self, record=False):
        """Stop ticking. Only a song that finished teaches anything: a cancelled or failed one
        would record a step that was cut short as if that were its normal speed, and every later
        countdown would come up short."""
        self._stop.set()
        if record:
            self._finish_current()
            try:
                timing.record(self.measured)
            except Exception:                                 # noqa: BLE001
                pass                                          # never let bookkeeping cost a song
        self.cur = None


def _rms(x):
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if x.size else 0.0


def decode_audio(src, dst, seconds=None):
    # 16 bit rather than 32 bit float halves the biggest temporary file: 11 MB a minute
    # instead of 21. The audio is normalised straight after this, and 16 bit carries far
    # more range than any of the models can hear, but the accuracy tests are what decide.
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-vn", "-sn", "-dn", "-ac", "2", "-ar", str(SR),
           "-t", str(min(MAX_SECONDS, seconds) if seconds else MAX_SECONDS), "-c:a", "pcm_s16le", str(dst)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise UserError("Reading that file took too long. Is it a normal audio file?")
    if r.returncode != 0 or not Path(dst).exists() or Path(dst).stat().st_size < 4096:
        raise UserError("That file could not be read as audio. Try an MP3, M4A, WAV or FLAC file.")
    x, sr = sf.read(dst, dtype="float32", always_2d=True)
    x = np.nan_to_num(x)
    if len(x) < 2 * SR:
        raise UserError("That audio is shorter than 2 seconds.")
    peak, rms = float(np.abs(x).max()), _rms(x)
    if peak < 1e-4 or rms < 1e-5:
        raise UserError("That audio is silent.")
    gain = min(0.95 / peak, 0.1 / rms)                      # about -20 dBFS, never clipping
    return np.ascontiguousarray(x * gain, dtype=np.float32)


def _grid_fit(t, bpm, div=4, tol=0.035, win=8.0):
    """Share of onsets within tol of a 16th-note grid, best phase per 8 s window (so small tempo drift is fine)."""
    step = 60.0 / bpm / div
    ph = np.linspace(0, step, 48, endpoint=False)
    on = tot = 0
    for w in np.arange(t[0], t[-1] + 1e-9, win):
        tt = t[(t >= w) & (t < w + win)]
        if len(tt) < 3:
            continue
        hit = np.abs(((tt[None, :] - ph[:, None] + step / 2) % step) - step / 2) < tol
        on += hit.sum(1).max()
        tot += len(tt)
    return on / max(tot, 1)


def _grid_excess(t, bpm, rng):
    """How much better the real onsets fit this tempo's grid than random onsets would."""
    rnd = np.mean([_grid_fit(np.sort(rng.uniform(t[0], t[-1], len(t))), bpm) for _ in range(3)])
    return _grid_fit(t, bpm) - rnd


def refine_tempo(y, sr, bpm0, margin=0.08):
    """The beat tracker can lock onto 4/3 or 3/2 of the real tempo (Wonderwall: 117.5 instead of 87).
    Try the related tempos, each fine-tuned by up to 3%, and keep the one whose grid explains the
    note onsets best. Only leave the tracker's own tempo when another is clearly better.
    Checked against 8 songs with known tempos (tests: 80, 80, 99, 85, 87, 100, 100, 124)."""
    import librosa
    t = librosa.onset.onset_detect(y=y, sr=sr, hop_length=256, units="time")
    if len(t) < 16:
        return bpm0
    rng = np.random.default_rng(0)
    rows = []
    for ratio in (1.0, 3 / 4, 4 / 3, 2 / 3, 3 / 2):
        c = bpm0 * ratio
        if not 55 <= c <= 190:
            continue
        rows.append(max(((_grid_excess(t, b, rng), b, ratio) for b in c * (1 + np.linspace(-0.03, 0.03, 25))),
                        key=lambda r: r[0]))
    own = next(r for r in rows if r[2] == 1.0)
    best = max(rows, key=lambda r: r[0])
    return float(best[1] if best[0] >= own[0] + margin else own[1])


def detect_tempo(x):
    """Tempo only sets the BPM the piano shows (and its bar lines); note timing is exact either way."""
    import librosa
    try:
        y = librosa.resample(x.mean(axis=1), orig_sr=SR, target_sr=22050)
        tempo, _ = librosa.beat.beat_track(y=y, sr=22050)
        bpm = float(np.atleast_1d(tempo)[0])
    except Exception:  # noqa: BLE001
        return 120.0
    if not np.isfinite(bpm) or bpm <= 0:
        return 120.0
    while bpm < 70:
        bpm *= 2
    while bpm > 170:
        bpm /= 2
    try:
        span = 120 * 22050                                  # a 2-minute stretch from the middle is plenty
        start = max(0, len(y) // 2 - span // 2)
        bpm = refine_tempo(y[start:start + span], 22050, bpm)
    except Exception:  # noqa: BLE001
        pass
    return round(bpm, 1)


BEAT_TIGHTNESS = 100          # how strongly the beat tracker holds a steady tempo; lower follows rubato more


def detect_beats(x, bpm, tightness=BEAT_TIGHTNESS):
    """The times the beat falls, following the performance. None when they are not trustworthy,
    in which case the song keeps a single fixed tempo exactly as before."""
    import librosa
    try:
        y = librosa.resample(x.mean(axis=1), orig_sr=SR, target_sr=22050)
        hop = 512
        env = librosa.onset.onset_strength(y=y, sr=22050, hop_length=hop)
        _, frames = librosa.beat.beat_track(onset_envelope=env, sr=22050, hop_length=hop,
                                            start_bpm=float(bpm), tightness=float(tightness), trim=False)
        beats = librosa.frames_to_time(frames, sr=22050, hop_length=hop)
    except Exception:  # noqa: BLE001
        return None
    return beats if usable_beats(beats, len(x) / SR) else None


def usable_beats(beats, seconds):
    """A grid is only worth writing if it is steady enough to read and covers the song."""
    b = np.asarray(beats, dtype=float)
    if len(b) < 16:
        return False
    d = np.diff(b)
    if np.any(d < 0.2) or np.any(d > 2.0):
        return False
    jumps = np.abs(np.log(d[1:] / d[:-1])) > np.log(1.35)       # one beat 35% longer or shorter than the last
    if jumps.mean() > 0.10:
        return False
    return (b[-1] - b[0]) >= 0.6 * seconds


def beat_accents(beats, notes):
    """How heavy each beat is: notes starting on it, with bass notes and loud notes counting extra.
    Bars tend to begin on the heaviest beat."""
    b = np.asarray(beats, dtype=float)
    starts = np.array([n.start for n in notes])
    pitch = np.array([n.pitch for n in notes])
    vel = np.array([n.velocity for n in notes], dtype=float)
    acc = np.zeros(len(b))
    for j, t in enumerate(b):
        width = 0.07 if j + 1 >= len(b) else min(0.07, 0.3 * (b[j + 1] - t))
        near = np.abs(starts - t) < width
        if near.any():
            acc[j] = near.sum() + 2.0 * (pitch[near] <= 52).sum() + vel[near].sum() / 100.0
    return acc


BASS_TOP = 52                  # MIDI note: at or below this counts as a bass note (E3)


def _bass_onsets(notes, with_weight=False):
    """Times bass notes start, with notes struck together counted once (keeping the loudest)."""
    hits = sorted((n.start, n.velocity) for n in notes if n.pitch <= BASS_TOP)
    t, w = [], []
    for s, v in hits:
        if t and s - t[-1] <= 0.1:
            w[-1] = max(w[-1], v)
        else:
            t.append(s)
            w.append(v)
    return (np.array(t), np.array(w, dtype=float)) if with_weight else np.array(t)


def _beat_position(b, t):
    """Where time t falls, counted in beats (fractional)."""
    i = np.clip(np.searchsorted(b, t) - 1, 0, len(b) - 2)
    return i + (t - b[i]) / (b[i + 1] - b[i])


def _bass_period(b, notes):
    """How many beats usually pass between bass notes (0 if there is no clear bass)."""
    onsets = _bass_onsets(notes)
    onsets = onsets[(onsets > b[0]) & (onsets < b[-1])]
    if len(onsets) < 8:
        return 0.0
    return float(np.median(np.diff(_beat_position(b, onsets))))


def choose_meter(beats, notes):
    """Returns (beats, beats_per_bar, downbeat).

    Three classic mistakes are caught with the bass, the steadiest clue to where bars fall:
    - the beat finder locked onto the off-beats: bass notes land between the beats, so shift half a beat;
    - it counted eighth notes (84 BPM read as 168): the bass comes every 6 or 8 beats, so drop every other;
    - a waltz: the bass comes every 3 beats, so bars are 3 beats long.
    """
    b = np.asarray(beats, dtype=float)
    if not notes or len(b) < 8:
        return b, 4, 0
    onsets, weight = _bass_onsets(notes, with_weight=True)
    keep = (onsets > b[0]) & (onsets < b[-1])
    onsets, weight = onsets[keep], weight[keep]
    if len(onsets) >= 8:
        frac = _beat_position(b, onsets) % 1.0
        on_beat = weight[(frac < 0.2) | (frac > 0.8)].sum()           # how hard, not just how many
        mid_beat = weight[np.abs(frac - 0.5) < 0.2].sum()
        if mid_beat > OFFBEAT_SHIFT * max(on_beat, 1e-9):
            b = (b[:-1] + b[1:]) / 2.0
    period = _bass_period(b, notes)
    if (abs(period - 8) <= 0.6 or abs(period - 6) <= 0.6) and np.median(np.diff(b)) * 2 <= 1.5:
        pos = _beat_position(b, onsets)
        even = weight[np.round(pos) % 2 == 0].sum() >= weight[np.round(pos) % 2 == 1].sum() if len(pos) else True
        b = b[0::2] if even else b[1::2]
        period = _bass_period(b, notes)
    per_bar = 3 if abs(period - 3) <= 0.4 else 4
    if len(onsets) >= 8:                                                # bars start where the bass is heaviest
        pos = np.round(_beat_position(b, onsets)).astype(int) % per_bar
        downbeat = int(np.argmax([weight[pos == k].sum() for k in range(per_bar)]))
    else:
        acc = beat_accents(b, notes)
        downbeat = int(np.argmax([acc[k::per_bar].mean() for k in range(per_bar)]))
    return b, per_bar, downbeat


OFFBEAT_SHIFT = 1.1


def bass_consistency(grid, notes):
    """In a grid that follows the music, the bass falls at the same few places in every bar.
    Share of bass notes at the two most common places (to the nearest 16th). None: too little bass to tell."""
    onsets = _bass_onsets(notes)
    if len(onsets) < 8:
        return None
    bar = grid.per_bar * mx.PPQ
    places = np.round(np.array([grid.tick(t) % bar for t in onsets]) / (mx.PPQ / 4)).astype(int) % (grid.per_bar * 4)
    counts = np.sort(np.bincount(places, minlength=grid.per_bar * 4))[::-1]
    return float(counts[:2].sum() / len(onsets))


BASS_MIN_CONSISTENCY = 0.70


def grid_fit(grid, notes):
    """Share of note starts within a 64th note of a 16th-note position in the written file.
    Random placement scores about 0.5; a grid that follows the music scores near 1."""
    if not notes:
        return 0.0
    q = mx.PPQ / 4
    ticks = np.array([grid.tick(n.start) for n in notes], dtype=float)
    return float(np.mean(np.abs(((ticks + q / 2) % q) - q / 2) <= q / 4))


GRID_MIN_FIT = 0.95


def align_beats(beats, notes):
    """Move the whole grid onto the notes. The beat finder measures onsets with a small, steady lag
    (tens of milliseconds), which would write every note just off its beat."""
    b = np.asarray(beats, dtype=float)
    starts = np.array([n.start for n in notes if b[0] <= n.start <= b[-1]])
    if len(starts) < 16:
        return b
    i = np.clip(np.searchsorted(b, starts), 1, len(b) - 1)
    nearest = np.where(starts - b[i - 1] < b[i] - starts, b[i - 1], b[i])
    local = np.diff(b).mean()
    resid = starts - nearest
    resid = resid[np.abs(resid) < 0.15 * local]
    return b + float(np.median(resid)) if len(resid) >= 16 else b


def plan_score_grid(x, notes, bpm):
    """(beats, beats_per_bar, downbeat) for a readable score, or None to keep today's fixed tempo.
    The grid is only used when the song's own notes line up with it."""
    beats = detect_beats(x, bpm)
    if beats is None or not notes:
        return None
    b, per_bar, downbeat = choose_meter(align_beats(beats, notes), notes)
    b = align_beats(b, notes)
    if not usable_beats(b, len(x) / SR):
        return None
    grid = mx.TimeGrid(bpm, b, downbeat, per_bar)
    if grid_fit(grid, notes) < GRID_MIN_FIT:
        return None
    consistency = bass_consistency(grid, notes)
    if consistency is not None and consistency < BASS_MIN_CONSISTENCY:
        return None                                   # the grid drifts against the bars: keep the fixed tempo
    return b, per_bar, downbeat


AUTO_EXCERPT_S = 8               # three excerpts this long are separated to decide the mode


class _Quiet:
    """Stands in for a progress bar and a job while the mode is being decided."""
    cancelled = False

    def set(self, _):
        pass


def stem_shares(x):
    """Share of the sound in each separated part (vocals, drums, bass, other), from three short
    excerpts of the song. A solo piano recording is nearly all "other"."""
    n, length = len(x), int(AUTO_EXCERPT_S * SR)
    if n <= 3 * length:
        clip = x
    else:
        clip = np.concatenate([x[int(n * f) - length // 2:int(n * f) + length // 2] for f in (0.25, 0.5, 0.75)])
    stems = separate(np.ascontiguousarray(clip), _Quiet(), _Quiet())
    energy = {k: float(np.mean(np.square(v, dtype=np.float64))) for k, v in stems.items()}
    total = sum(energy.values()) or 1.0
    return {k: e / total for k, e in energy.items()}


AUTO_MAX_VOCALS = 0.03
AUTO_MAX_DRUMS = 0.03
AUTO_MAX_BASS = 0.05


def decide_mode(shares):
    """"piano" for a solo piano recording, otherwise "arrange" (the piano version of any song)."""
    solo = (shares.get("vocals", 1) < AUTO_MAX_VOCALS and shares.get("drums", 1) < AUTO_MAX_DRUMS
            and shares.get("bass", 1) < AUTO_MAX_BASS)
    return "piano" if solo else "arrange"


def run_transkun(x):
    import torch
    from transkun.Data import writeMidi
    model = MODELS.transkun()
    with torch.inference_mode():
        # 16 second chunks starting every 12 seconds. The chunk length is the model's own and
        # shortening it ruins accuracy (1.000 at 16 s, 0.599 at 8 s on the piano test). The gap
        # between chunks is ours: 12 s scores the same 1.000 on piano and slightly better on the
        # band test than the 8 s default (0.813 against 0.798), with half as many chunks to run.
        notes = model.transcribe(torch.from_numpy(np.ascontiguousarray(x)),
                                 stepInSecond=12, segmentSizeInSecond=16, discardSecondHalf=False)
    pm = writeMidi(notes)
    ins = pm.instruments[0] if pm.instruments else None
    if ins is None:
        return [], []
    ns = [mx.Note(n.start, n.end, n.pitch, n.velocity) for n in ins.notes if 21 <= n.pitch <= 108]
    # Both pedals the model hears: sustain (64) and the soft pedal (67). Only sustain used to
    # be kept, so every soft passage lost its una corda. Each press is (time, pedal, depth).
    pedal = sorted((c.time, c.number, c.value) for c in ins.control_changes if c.number in (64, 67))
    return ns, pedal


SECOND_GRID_OFFSET = 6.0      # half the gap between the model's chunks
SAME_NOTE_WITHIN = 0.15       # measured: 80 ms let a near duplicate through, 150 ms does not


def listen_twice(audio, notes, transcribe, prog=None):
    """Transcribe again with the model's chunk boundaries moved, and add what it missed.

    Transkun reads 16 second chunks every 12. A note sitting awkwardly inside a chunk can be
    missed entirely, which is how Fracture loses its low D at 14 seconds and again at 3:13 while
    the same passage transcribes perfectly on its own. Padding silence in front moves every
    boundary, so those notes fall somewhere else in a chunk and are heard.

    Measured both ways before shipping. On a song where every note is known: 180 notes at
    precision 1.000 on one pass, and still 1.000 after merging, so nothing wrong is added. On
    Fracture: three of the four missing low Ds recovered. It costs about as long again, which is
    why it is something you turn on rather than something that always happens.
    """
    import numpy as np
    if prog:
        prog.add_stage("second-listen", "Listening again for notes between the chunks",
                       SPEED["transkun"] * (len(audio) / SR))
    pad = np.zeros((int(SECOND_GRID_OFFSET * SR), audio.shape[1]), dtype=audio.dtype)
    try:
        heard = transcribe(np.concatenate([pad, audio], axis=0))
    except Exception:                                    # noqa: BLE001
        return notes, 0                                  # a second opinion is never worth a song
    moved = [mx.Note(n.start - SECOND_GRID_OFFSET, n.end - SECOND_GRID_OFFSET, n.pitch, n.velocity)
             for n in heard if n.start - SECOND_GRID_OFFSET >= -0.05]

    when = {}
    for n in notes:
        when.setdefault(n.pitch, []).append(n.start)
    kept, added = list(notes), 0
    for n in moved:
        if any(abs(t - n.start) < SAME_NOTE_WITHIN for t in when.get(n.pitch, ())):
            continue
        kept.append(n)
        when.setdefault(n.pitch, []).append(n.start)
        added += 1
    kept.sort(key=lambda n: (n.start, n.pitch))
    return kept, added


NOTED = []          # what the second listen heard, for the song's details


def all_88(audio, notes, transcribe, prog=None, what="notes"):
    """Fold in the very low and very high keys the listeners cannot reach straight on.

    Costs nothing on songs that stay in the middle of the keyboard: the second listen only happens
    when the first pass found notes near the edges (app/extremes.py)."""
    # Shifting down stretches the audio, shifting up shortens it, so the two ends cost differently.
    per_second = SPEED["transkun"] if what in ("piano", "chords") else SPEED["basic_pitch"]

    def say(zone, seconds):
        if prog:
            stretched = seconds * (0.5 if zone == "low" else 2.0)
            prog.add_stage(f"relisten-{zone}-{what}",
                           f"Listening again for the very {'low' if zone == 'low' else 'high'} notes",
                           stretched * per_second)
    out, said = extremes.reach_all_88(audio, SR, notes, transcribe, mx.Note, progress=say)
    NOTED.append(f"{what}: {said}") if said else None       # kept for the song's details, not a log call
    return out


def run_basic_pitch(stem, path, fmin, fmax):
    # Basic Pitch mixes to mono itself before doing anything, so handing it mono 16 bit
    # feeds it the same signal for a quarter of the disk: a 4 minute stem is about 21 MB
    # instead of about 85 MB. That matters on a Mac that is nearly full.
    mono = stem.mean(axis=1) if getattr(stem, "ndim", 1) > 1 else stem
    sf.write(path, mono, SR, subtype="PCM_16")
    from basic_pitch.inference import predict
    _, pm, _ = predict(str(path), MODELS.basic_pitch(), minimum_frequency=fmin, maximum_frequency=fmax)
    return [mx.Note(n.start, n.end, n.pitch, n.velocity) for i in pm.instruments for n in i.notes]


def separate(x, prog, job):
    import torch
    from demucs.apply import apply_model
    model = MODELS.demucs()
    wav = torch.from_numpy(x.T.copy())
    ref = wav.mean(0)
    mu, sd = ref.mean(), ref.std() + 1e-8
    length = wav.shape[1]
    inner = getattr(model, "models", None)
    seg_s = getattr(model, "segment", None) or (getattr(inner[0], "segment", None) if inner else None) or 7.8
    seg = float(seg_s) * SR

    def cb(d):
        # demucs reports each chunk with its start sample; there is no total, so we use our own length.
        if job.cancelled:
            raise Cancelled()
        off = d.get("segment_offset")
        if off is not None and d.get("state") == "end":
            prog.set((off + seg) / max(1, length))

    with torch.inference_mode():
        out = apply_model(model, ((wav - mu) / sd)[None], device="cpu", split=True, overlap=0.25,
                          shifts=0, progress=False, callback=cb)[0]
    out = out * sd + mu
    return {name: np.ascontiguousarray(out[i].numpy().T) for i, name in enumerate(model.sources)}


PREVIEW_RATE = 22050
PREVIEWS_KEPT = 30                 # older previews are deleted and remade when Preview is pressed


def render_preview(midi_path, mp3_path, workdir):
    """Play the MIDI through the Mac's own General MIDI sounds so it can be heard in the browser."""
    bank = APPLE_GM if Path(APPLE_GM).exists() else FALLBACK_SF
    wav = Path(workdir) / "preview.wav"
    try:
        # Mono at 22 kHz and 64 kbps: a quarter of the old size for a preview through the Mac's own
        # rough piano sounds, where the extra quality was never audible anyway.
        subprocess.run([FLUIDSYNTH, "-ni", "-q", "-g", "0.7", "-r", str(PREVIEW_RATE), "-F", str(wav), bank, str(midi_path)],
                       capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
        if not wav.exists() or wav.stat().st_size < 10000:
            return False
        subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-i", str(wav), "-af", "loudnorm=I=-16:TP=-1.5",
                        "-ac", "1", "-b:a", "64k", str(mp3_path)], capture_output=True, timeout=600)
        return Path(mp3_path).exists() and Path(mp3_path).stat().st_size > 1000
    except Exception:  # noqa: BLE001
        return False


def piano_parts(notes, pedal, split_hands):
    if not split_hands:
        return [mx.Part("Piano", 0, 0, notes, pedal)]
    right = [n for n in notes if n.pitch >= HAND_SPLIT]
    left = [n for n in notes if n.pitch < HAND_SPLIT]
    return [mx.Part("Right hand", 0, 0, right, pedal), mx.Part("Left hand", 1, 0, left, pedal)]


def plan_stages(job, seconds):
    """Expected seconds per step, corrected by how long these steps really took here before."""
    s = []
    if job.source == "youtube":
        s.append(("download", "Downloading the song", 8 + seconds * 0.02))
    s.append(("decode", "Reading the audio", 2 + seconds * 0.01))
    auto = job.mode == "auto" or getattr(job, "auto", False)
    if auto:
        s.append(("decide", "Listening to pick the best mode", 3 + 3 * AUTO_EXCERPT_S * SPEED["demucs"]))
    mode = "arrange" if job.mode == "auto" else job.mode        # plan for the slower choice until decided
    if mode in ("arrange", "band"):
        s.append(("separate", "Separating the instruments", seconds * SPEED["demucs"]))
    if mode == "arrange":
        s.append(("melody", "Finding the sung melody", seconds * SPEED["basic_pitch"]))
    if mode == "band":
        s += [("melody", "Finding the melody", seconds * SPEED["basic_pitch"]),
              ("chords", "Finding the chords", seconds * SPEED["transkun"]),
              ("bass", "Finding the bass line", seconds * SPEED["basic_pitch"]),
              ("drums", "Finding the drums", seconds * SPEED["drums"])]
    else:
        s.append(("notes", "Finding every piano note", seconds * SPEED["transkun"]))
    s += [("tempo", "Finding the tempo", 2 + seconds * 0.02),
          ("write", "Writing and checking the MIDI file", 3 + seconds * 0.03)]
    return [(key, label, secs * timing.correction(key)) for key, label, secs in s]


def unique_path(folder, name):
    p = Path(folder) / name
    n = 2
    while p.exists():
        p = Path(folder) / (Path(name).stem[: usb.NAME_LIMIT - 4] + f" {n}.mid")
        n += 1
    return p


def process(job, work_root, lib_dir, on_update):
    work = Path(work_root) / job.id
    work.mkdir(parents=True, exist_ok=True)
    lib_dir = Path(lib_dir)
    meta_dir = lib_dir / ".clavinova"
    meta_dir.mkdir(parents=True, exist_ok=True)
    # What a song needs depends on how long it is: the separated parts are written out
    # while it works. A flat limit passed a nearly full Mac and then ran out mid song.
    minutes = max(1.0, float(job.duration_hint or 240) / 60.0)
    per_minute = 30 if job.mode in ("arrange", "band") else 10
    needed = int((300 + per_minute * minutes) * 1024 * 1024)
    free = shutil.disk_usage(work).free
    if free < needed:
        raise UserError(
            f"This song needs about {needed / 1e9:.1f} GB of free space and your Mac has "
            f"{free / 1e9:.1f} GB. Free some up and try again. Restarting usually returns "
            f"several GB, because macOS keeps memory on the disk.")

    seconds = float(job.duration_hint or 240)
    if job.limit_seconds:
        seconds = min(seconds, float(job.limit_seconds))
    prog = Progress(job, plan_stages(job, seconds), on_update)
    try:
        if job.source == "youtube":
            prog.start("download", timer=False)
            try:
                src = sources.download_youtube_audio(job.video_id, work, on_progress=prog.set, cancel=lambda: job.cancelled, seconds=job.limit_seconds)
            except Cancelled:
                raise
            except sources.SlowDown as e:
                raise UserError(str(e))
            except Exception as e:  # noqa: BLE001
                if job.cancelled:
                    raise Cancelled()
                friendly = UserError(sources.friendly_download_error(str(e)))
                friendly.raw = str(e)          # so the engine can tell a YouTube change from a bad song
                raise friendly
        else:
            src = Path(job.upload_path)

        prog.start("decode")
        x = decode_audio(src, work / "audio.wav", job.limit_seconds)
        seconds = len(x) / SR
        prog.stages = plan_stages(job, seconds)                 # re-plan with the real length
        prog.total = sum(s[2] for s in prog.stages)
        mix_rms = _rms(x.mean(axis=1))

        if job.mode == "auto":
            # Separate a few seconds of the song and see how much is voice, drums and bass
            # (tests/test_auto_mode.py). Solo piano gets the more accurate piano mode.
            prog.start("decide")
            job.auto = True
            try:
                job.auto_shares = stem_shares(x)
                job.mode = decide_mode(job.auto_shares)
            except Exception:  # noqa: BLE001
                job.auto_shares, job.mode = None, "arrange"       # works for any recording
            prog.stages = plan_stages(job, seconds)
            prog.total = sum(st[2] for st in prog.stages)

        parts = []
        if job.mode == "piano":
            prog.start("notes")
            notes, pedal = run_transkun(x)
            if job.listen_twice:
                notes, _ = listen_twice(x, notes, lambda a: run_transkun(a)[0], prog)
            notes = all_88(x, notes, lambda a: run_transkun(a)[0], prog, "piano")
            parts = piano_parts(notes, pedal, job.split_hands)
        elif job.mode == "arrange":
            prog.start("separate", timer=False)
            stems = separate(x, prog, job)
            prog.start("melody")
            melody = []
            if _rms(stems["vocals"].mean(axis=1)) >= STEM_GATE * mix_rms:
                melody = postproc.mono(run_basic_pitch(stems["vocals"], work / "vocals.wav", 80, 1400))
            accompaniment = stems["bass"] + stems["other"]
            if KEEP_VOCALS_IN_PIANO:
                accompaniment = accompaniment + stems["vocals"]
            del stems
            gc.collect()
            prog.start("notes")
            notes, pedal = run_transkun(accompaniment)
            if job.listen_twice:
                notes, _ = listen_twice(accompaniment, notes, lambda a: run_transkun(a)[0], prog)
            notes = all_88(accompaniment, notes, lambda a: run_transkun(a)[0], prog, "piano")
            del accompaniment
            parts = piano_parts(notes, pedal, job.split_hands)
            parts[0].notes = parts[0].notes + melody          # the sung melody belongs to the right hand
        else:
            prog.start("separate", timer=False)
            stems = separate(x, prog, job)
            present = {k: _rms(v.mean(axis=1)) >= STEM_GATE * mix_rms for k, v in stems.items()}

            prog.start("melody")
            melody = []
            if present["vocals"]:
                melody = postproc.mono(run_basic_pitch(stems["vocals"], work / "vocals.wav", 80, 1400))
                melody = all_88(stems["vocals"], melody,
                                lambda a: postproc.mono(run_basic_pitch(a, work / "vocals-again.wav", 80, 1400)),
                                prog, "melody")
            prog.start("chords")
            chords, pedal = ([], [])
            if present["other"]:
                chords, pedal = run_transkun(stems["other"])
                chords = postproc.ghost_octave(chords, dv=6, maxdur=0.06)
            prog.start("bass")
            bass = []
            if present["bass"]:
                bass = postproc.mono(run_basic_pitch(stems["bass"], work / "bass.wav", 30, 400))
                bass = all_88(stems["bass"], bass,
                              lambda a: postproc.mono(run_basic_pitch(a, work / "bass-again.wav", 30, 400)),
                              prog, "bass")
                bass = postproc.rel_vel(bass, 0.7)
            prog.start("drums")
            # Imported here rather than at the top. It pulls in scipy.signal, which costs
            # 735 ms on its own, and the only thing that ever needs it is this line. Paying
            # that on every launch, to show a page that cannot use it, was most of the wait
            # before the window turned into the app.
            import drums as drumkit
            hits = drumkit.transcribe_drums(stems["drums"].mean(axis=1), SR, mix_rms)
            drum_notes = [mx.Note(t, t + 0.1, p, v) for t, p, v in hits]
            del stems
            gc.collect()
            parts = [mx.Part("Melody", 0, int(job.melody_program), melody),
                     mx.Part("Chords", 1, 0, chords, pedal),
                     mx.Part("Bass", 2, 33, bass),
                     mx.Part("Drums", 9, 0, drum_notes)]

        total_notes = sum(len(p.notes) for p in parts)
        if total_notes == 0:
            raise UserError("No notes were found in that recording. Is it silent, or only talking?")

        prog.start("tempo")
        bpm = detect_tempo(x)
        # A readable score: bar lines that follow the performance, only when the song's own notes
        # line up with them (tests/test_score_grid.py). Otherwise the fixed tempo, exactly as before.
        all_notes = [n for p in parts if p.channel != 9 for n in p.notes]
        try:
            plan = plan_score_grid(x, all_notes, bpm)
        except Exception:  # noqa: BLE001
            plan = None
        beats, per_bar, downbeat = plan if plan else (None, 4, 0)
        if plan:
            bpm = mx.TimeGrid(bpm, beats, downbeat, per_bar).first_bpm()
        if job.limit_seconds:
            # Only as much of the recording as was asked for, taken down over the last few seconds
            # so it does not stop mid-bar with the pedal still down. This has to come after the bar
            # lines are worked out, because that step moves notes slightly, and a note moved past
            # the end is exactly what this is here to prevent.
            ends_at = min(float(job.limit_seconds), len(x) / SR)
            for part in parts:
                part.notes, part.pedal = postproc.fade_out(part.notes, part.pedal, ends_at)

        del x
        gc.collect()

        prog.start("write")
        parts = [p for p in parts if p.notes]
        out = unique_path(lib_dir, usb.safe_filename(job.title))
        tmp = work / "song.mid"
        mx.write_smf(parts, tmp, bpm, job.title, beats, downbeat, per_bar)
        problems = mx.verify_smf(tmp, parts, bpm, beats, downbeat, per_bar)
        if problems:
            raise RuntimeError("MIDI self-check failed: " + "; ".join(problems))
        partial = meta_dir / (out.name + ".partial")
        shutil.copyfile(tmp, partial)
        os.replace(partial, out)                        # a stopped song never leaves a half-written file
        preview = meta_dir / (out.stem + ".mp3")
        # A batch goes straight to the flash drive: its preview is made only if Preview is pressed.
        has_preview = False if job.send_to_drive else render_preview(out, preview, work)
        result = {
            "file": out.name,
            "title": job.title,
            "mode": job.mode,
            "auto": bool(getattr(job, "auto", False)),
            "auto_shares": getattr(job, "auto_shares", None),
            "bpm": bpm,
            "score_grid": f"{per_bar}/4" if plan else None,   # bar lines that follow the performance
            "seconds": round(seconds, 1),
            "parts": [{"name": p.name, "notes": len(p.notes), "channel": p.channel + 1} for p in parts],
            "notes": total_notes,
            "preview": has_preview,
            "video_id": job.video_id,
            "created": time.time(),
        }
        (meta_dir / (out.stem + ".json")).write_text(json.dumps(result, indent=1))
        prog.stop(record=True)                  # finished properly: worth learning from
        return result
    finally:
        prog.stop()
        shutil.rmtree(work, ignore_errors=True)
        gc.collect()
