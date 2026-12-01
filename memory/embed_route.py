"""GPU embedding route for the memory server.

Off unless MEMORY_EMBED_GPU=1; the GPU child (embed_gpu.py) ships separately.

When on, a text whose model input (prompt + text, tokenized by the server's own sentence-transformers
model) is at most MEMORY_EMBED_GPU_ROUTER tokens goes to a child process (embed_gpu.py, in its own
venv) that runs the OpenVINO IR on the iGPU. Everything else, and every failure, goes through the
in-process CPU model exactly as before. Both paths compute the same function (Phase 0c: min cosine
0.9999998), so the embedder fingerprint does not change; each text's device ("gpu" / "cpu") is
returned for the embed_dev stamp.

Rules (MOTION.md design 3-7):
- The IR's .ov.sha256 is checked here before every spawn; a mismatch turns the path off, never
  the server.
- The child gets a built environment (HOME, PATH, cache dirs), none of the server's.
- A child start (spawn, READY, canary) runs in a background thread with its own bound; a call
  that finds the child not ready goes to the CPU without waiting.
- One GPU call at a time. A query never waits for it; a document waits up to DOC_WAIT seconds (50).
- After a kill or a failed start, the next start waits RETRY_S: 300 s after the first strike of the day, 900 s after
  later ones (the kernel log, 2026-11-30: a GPU still busy with a killed child's work failed two quick restarts and
  was clean by +9 min).
- Every GPU call has CALL_BOUND seconds; on expiry, a dead child, a garbled reply, a wrong
  dimension or a non-finite value, the child is killed and that text goes to the CPU.
- The path goes OFF at MAX_STRIKES strikes inside STRIKE_WINDOW_S (an hour); a strike stops counting toward the
  backoff after a day. `status()` shows the lifetime total and the recent counts.
- Each GPU call's bound scales with its length: CALL_BASE_S + CALL_PER_1K_S per 1,000 tokens (5 s + 13 s: 31.6 s at
  2,048). P1h: some lengths' repeat calls run a slower length-specific kernel (up to 13-14 s near 2,000 tokens);
  13 s per 1,000 keeps every warm call seen at <= half its bound. A hung query still fails in ~5 s.
- After each GPU call the parent reads the child's RSS (same uid, /proc). A child over RECYCLE_RSS_MB is retired
  between calls (stdin closed: its normal exit; SIGKILL after 10 s) and a new one starts at once in the background.
  Not a strike, no backoff. It cannot loop: inside RECYCLE_MIN_GAP_S of the last recycle it waits (logged once per
  child) and recycles at the first call after the gap if RSS is still over; a child already over the ceiling right
  after its start is never recycled (logged once). `status()` reads the child's RSS and GPU memory when asked, and
  counts recycles.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import select
import struct
import subprocess
import threading
import time

import numpy as np

DIM = 1024
REQ, VEC, ERR, RDY = b"EMB1", b"VEC1", b"ERR1", b"RDY1"
MAX_STRIKES = 3
# Packages installed from Intel's compute-runtime release, not from apt (the start record names them).
INTEL_PACKAGES = ("intel-igc-core-2", "intel-igc-opencl-2", "intel-opencl-icd", "libze-intel-gpu1", "libigdgmm12")
CANARY_MIN_COS = 0.9999
CANARY_MAX_NORM_DIFF = 1e-4
CANARY_MAX_ABS = 1e-5   # the export's line: f16 inference passes cos >= 0.9999 (0b: 0.9999356) but not this


def fdinfo_mib(line: str) -> float:
    """A DRM fdinfo size line in MiB. The kernel picks the unit per value (none = bytes, KiB, MiB): it divides by
    1,024 while the value stays a whole number, so a MiB-aligned size prints in MiB."""
    parts = line.split()
    unit = parts[2] if len(parts) > 2 else ""
    return int(parts[1]) * {"": 1 / 1048576.0, "KiB": 1 / 1024.0, "MiB": 1.0}[unit]


class GpuFault(Exception):
    """The child failed a call: the caller kills it and takes the CPU path."""


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class Route:
    def __init__(self, model, env=None, log=print, argv=None, child_env=None):
        """model: the server's SentenceTransformer (tokenize, encode, prompts).
        env: settings (default os.environ). argv / child_env: test overrides for the child command
        and its environment; production builds both from env."""
        env = os.environ if env is None else env
        self.model = model
        self.log = log
        self.enabled = env.get("MEMORY_EMBED_GPU", "") == "1"
        here = os.path.dirname(os.path.abspath(__file__))
        self.python = env.get("MEMORY_EMBED_GPU_PYTHON", "/opt/memory/venv-ov/bin/python")
        self.script = env.get("MEMORY_EMBED_GPU_SCRIPT", os.path.join(here, "embed_gpu.py"))
        self.model_dir = env.get("MEMORY_EMBED_GPU_MODEL", "/opt/memory/models/voyage-4-nano-ov")
        self.home = env.get("MEMORY_EMBED_GPU_HOME", "/var/lib/memory/ov-home")
        # 2,048 (MOTION §After P1d): a warm call at that length is ~4.5 s, about 2x clear of i915's fence timeout
        # (CONFIG_DRM_I915_FENCE_TIMEOUT, 10 s by default; 10000 on the kernel this was built on, read 2026-11-30); every
        # stall on record was a fence expiry on a longer input.
        self.router = int(env.get("MEMORY_EMBED_GPU_ROUTER", "2048"))
        self.call_base = float(env.get("MEMORY_EMBED_GPU_CALL_BASE_S", "5"))
        # 13 s per 1,000 (P1h, the rule written before the run): the smallest whole figure that puts the slowest
        # warm call seen (12.99 s at 1,661 tokens; 12.63 s/1k needed) at <= half its bound. 31.6 s at 2,048.
        self.call_per_1k = float(env.get("MEMORY_EMBED_GPU_CALL_PER_1K_S", "13"))
        self.start_bound = float(env.get("MEMORY_EMBED_GPU_START_S", "120"))
        self.doc_wait = float(env.get("MEMORY_EMBED_GPU_DOC_WAIT_S", "50"))
        self.retry_s = [float(x) for x in env.get("MEMORY_EMBED_GPU_RETRY_S", "300,900").split(",")]
        self.strike_window = float(env.get("MEMORY_EMBED_GPU_STRIKE_WINDOW_S", "3600"))
        self.strike_expiry = float(env.get("MEMORY_EMBED_GPU_STRIKE_EXPIRY_S", "86400"))
        # MOTION §Recycle rule, the number from P1f: RSS 460 MB after start, 758 MB at its highest with ~97 % of the
        # lengths under router 2,048 seen. 2,048 MB is a generous ceiling (idle RAM is wasted RAM), there for
        # a leak the soak could not see. 0 = never.
        self.recycle_rss_mb = float(env.get("MEMORY_EMBED_GPU_RECYCLE_RSS_MB", "2048"))
        # At ~26 kB per call (P1f's last 1,000, the most a leak could be) the ceiling is ~60,000 calls away, so an
        # hour between recycles only ever stops a loop (review, 2026-11-30).
        self.recycle_gap = float(env.get("MEMORY_EMBED_GPU_RECYCLE_MIN_GAP_S", "3600"))
        self.retire_wait = 10.0      # seconds the retired child gets to exit on EOF before SIGKILL
        self.recycles = 0
        self.last_recycle = None     # monotonic time of the last recycle
        self.recycle_hold = ""       # why this child will never be recycled (over the ceiling right after its start)
        self.recycle_wait_logged = False   # this child's gap wait has been logged
        self.rss_max = None          # the highest RSS read after a GPU call, any child
        self.wallclock = time.time   # tests may replace it
        self.strike_times: list = []
        self.argv = argv or [self.python, "-I", self.script, self.model_dir]
        self.child_env = child_env or {
            "HOME": self.home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
            "NEO_CACHE_PERSISTENT": "1", "NEO_CACHE_DIR": os.path.join(self.home, "neo-cache"),
        }
        self._tok = threading.Lock()    # HF fast tokenizers are not safe across threads (S3)
        self._gpu = threading.Lock()    # one GPU call at a time
        self._st = threading.Lock()     # state, strikes, counts
        self.proc = None
        self.state = "starting" if self.enabled else "off"   # off | starting | ready | down | disabled
        self.strikes = 0
        self.last_reason = "" if self.enabled else "MEMORY_EMBED_GPU is not 1"
        self.counts = {"gpu": 0, "cpu": 0, "fallback": 0}
        self.child_info: dict = {}
        self.last_kill: dict = {}

    # ---- public -------------------------------------------------------------------------------

    def start(self) -> None:
        """Start the child in the background (server boot). No-op when off."""
        if self.enabled:
            threading.Thread(target=self._start, name="embed-gpu-start", daemon=True).start()

    def embed(self, texts: list[str], mode: str = "document") -> tuple[list[list[float]], list[str]]:
        """Vectors for texts, plus "gpu" / "cpu" per text. With the GPU path not ready this is
        exactly the old call: one model.encode over all texts."""
        if self.state != "ready":
            vecs = self.model.encode(texts, prompt_name=mode, show_progress_bar=False).tolist()
            self._count("cpu", len(texts))
            return vecs, ["cpu"] * len(texts)
        prompt = self.model.prompts[mode]
        out: list = [None] * len(texts)
        devs = ["cpu"] * len(texts)
        cpu_idx = []
        for i, text in enumerate(texts):
            v = None
            ids = self._ids(prompt + text)
            if ids is not None and len(ids) <= self.router:
                v = self._try_gpu(ids, query=(mode == "query"))
            if v is None:
                cpu_idx.append(i)
            else:
                out[i], devs[i] = v, "gpu"
        if cpu_idx:
            cpu = self.model.encode([texts[i] for i in cpu_idx], prompt_name=mode, show_progress_bar=False)
            for j, i in enumerate(cpu_idx):
                out[i] = cpu[j].tolist()
        self._count("gpu", len(texts) - len(cpu_idx))
        self._count("cpu", len(cpu_idx))
        return out, devs

    def status(self) -> dict:
        mem = self._mem_now()
        with self._st:
            now = self.wallclock()
            return {"state": self.state, "strikes": self.strikes, "last_reason": self.last_reason,
                    "strikes_last_hour": sum(now - t < self.strike_window for t in self.strike_times),
                    "strikes_last_day": sum(now - t < self.strike_expiry for t in self.strike_times),
                    "router_tokens": self.router, "counts": dict(self.counts), "last_kill": dict(self.last_kill),
                    "recycles": self.recycles, "recycle_rss_mb": self.recycle_rss_mb, "recycle_hold": self.recycle_hold,
                    "child_rss_mb_max": self.rss_max, **mem}

    def _mem_now(self) -> dict:
        """The child's memory as of now, read for status (at status time; null when there is no child
        or /proc can't be read)."""
        proc = self.proc
        try:
            rss, drm = self._child_mem(proc.pid) if proc is not None else (None, None)
        except Exception:
            rss = drm = None
        return {"child_rss_mb": None if rss is None else round(rss, 1), "child_drm_mb": None if drm is None else round(drm, 1)}

    def close(self) -> None:
        with self._st:
            self.state = "off" if self.state != "disabled" else self.state
        self._kill()

    # ---- routing ------------------------------------------------------------------------------

    def _ids(self, model_input: str):
        """Token ids exactly as the model sees them (the router's N), or None to route to the CPU."""
        with self._tok:
            f = self.model.tokenize([model_input])
        ids = np.asarray(f["input_ids"])[0]
        mask = np.asarray(f["attention_mask"])[0]
        if not mask.all():    # one text never pads; if it did, the child's mean would be wrong
            return None
        return ids.astype("<i4")

    def _try_gpu(self, ids, query: bool):
        got = self._gpu.acquire(blocking=False) if query else self._gpu.acquire(timeout=self.doc_wait)
        if not got:
            self._count("fallback")
            return None
        try:
            if self.state != "ready":
                self._count("fallback")
                return None
            try:
                v = self._call(ids)
            except Exception as e:  # K1: whatever breaks, the text goes to the CPU and the child takes a strike
                self._count("fallback")
                self._strike(f"call: {e if isinstance(e, GpuFault) else f'{type(e).__name__}: {e}'}")
                return None
            try:
                self._after_call()
            except Exception as e:  # the vector is good; a reading or recycle bug must not reach the caller
                self.log(f"[persMEM] embed-gpu: after-call check failed: {type(e).__name__}: {e}")
            return v
        finally:
            self._gpu.release()

    def _count(self, key: str, n: int = 1) -> None:
        with self._st:
            self.counts[key] += n

    # ---- the child's memory and the recycle ---------------------------------------------------

    @staticmethod
    def _child_mem(pid: int, gpu: bool = True) -> tuple:
        """(RSS, GPU memory) of the child in MiB; None where unreadable (or gpu=False). GPU memory is i915's
        per-client drm-resident-system0 from the render fd's fdinfo (the weights and buffers live there, not in RSS)."""
        rss = drm = None
        try:
            with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as fh:
                for ln in fh:
                    if ln.startswith("VmRSS:"):
                        rss = int(ln.split()[1]) / 1024.0
                        break
        except (OSError, ValueError, IndexError):
            pass
        try:
            fds = os.listdir(f"/proc/{pid}/fd") if gpu else []
        except OSError:
            fds = []
        for fd in fds:
            try:
                if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/dri/"):
                    continue
                with open(f"/proc/{pid}/fdinfo/{fd}", encoding="ascii", errors="replace") as fh:
                    for ln in fh:
                        if ln.startswith("drm-resident-system0:"):
                            drm = fdinfo_mib(ln)
                            break
                if drm is not None:
                    break
            except (OSError, ValueError, IndexError):
                continue
        return rss, drm

    def _after_call(self) -> None:
        """Read the child's RSS after a good call; retire the child if it is over the ceiling, unless held.
        Caller holds the GPU lock, so this is between calls."""
        proc = self.proc
        if proc is None:
            return
        rss, _ = self._child_mem(proc.pid, gpu=False)
        if rss is None:
            return
        with self._st:
            self.rss_max = round(max(rss, self.rss_max or 0.0), 1)
        if self.recycle_rss_mb <= 0 or rss <= self.recycle_rss_mb:
            return
        with self._st:
            held, last = self.recycle_hold, self.last_recycle
        if held:
            return
        if last is not None and time.monotonic() - last < self.recycle_gap:
            # a wait, not a verdict: the first call after the gap recycles if RSS is still over
            with self._st:
                first, self.recycle_wait_logged = not self.recycle_wait_logged, True
            if first:
                self.log(f"[persMEM] embed-gpu: recycle waits: RSS {rss:.0f} MB is over the {self.recycle_rss_mb:.0f} MB "
                         f"ceiling, the last recycle was {time.monotonic() - last:.0f} s ago (gap {self.recycle_gap:.0f} s)")
            return
        self._recycle(rss)

    def _hold(self, why: str) -> None:
        """Never recycle this child (it was over the ceiling right after its start); log once. A new child (after a
        strike or a restart) is judged afresh."""
        with self._st:
            self.recycle_hold = why
        self.log(f"[persMEM] embed-gpu: recycle held for this child: {why}")

    def _recycle(self, rss: float) -> None:
        """Retire the child and start a new one in the background. Not a strike: closing stdin is the child's
        normal exit; SIGKILL only if it has not exited after retire_wait. Calls go to the CPU until the new
        child's canary passes. Caller holds the GPU lock."""
        with self._st:
            if self.state != "ready":
                return
            self.state = "starting"
            self.recycles += 1
            n = self.recycles
            self.last_recycle = time.monotonic()
        proc, self.proc = self.proc, None
        t0, how = time.monotonic(), "exited on EOF"
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=self.retire_wait)
        except subprocess.TimeoutExpired:
            self.proc, how = proc, "killed"
            if not self._kill():   # K3: never start a second child beside one the driver still holds
                with self._st:
                    self.state = "disabled"
                    self.last_reason = ("recycle: the old child did not die after SIGKILL and may keep a core busy: "
                                        "a memory restart clears it")
                self.log(f"[persMEM] embed-gpu: {self.last_reason}; GPU path OFF until restart")
                return
        try:
            proc.stdout.close()
        except Exception:
            pass
        self.log(f"[persMEM] embed-gpu: recycle {n}: child RSS {rss:.0f} MB over {self.recycle_rss_mb:.0f} MB; "
                 f"old child {how} in {time.monotonic() - t0:.1f}s; starting a new one (not a strike)")
        threading.Thread(target=self._start, name="embed-gpu-recycle", daemon=True).start()

    # ---- the child ----------------------------------------------------------------------------

    def _call(self, ids, deadline: float | None = None) -> list[float]:
        """One text through the child, within CALL_BOUND (or an earlier deadline). Caller holds the GPU lock."""
        proc = self.proc
        if proc is None or proc.poll() is not None:
            raise GpuFault("child not running")
        bound = time.monotonic() + self.call_base + self.call_per_1k * len(ids) / 1000.0
        deadline = bound if deadline is None else min(deadline, bound)
        try:
            proc.stdin.write(REQ + struct.pack("<I", len(ids)) + ids.tobytes())
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise GpuFault(f"write: {e}")
        magic, body = self._read_frame(proc, deadline)
        if magic == ERR:
            raise GpuFault("child error: " + body.decode("utf-8", "replace")[:200])
        if magic != VEC or len(body) != 4 * DIM:
            raise GpuFault(f"bad reply {magic!r} with {len(body)} bytes")
        v = np.frombuffer(body, dtype="<f4")
        if not np.isfinite(v).all():
            raise GpuFault("non-finite vector")
        return v.astype(np.float32).tolist()

    @staticmethod
    def _read_exact(proc, n: int, deadline: float) -> bytes:
        """Read n bytes of this child's output by the deadline. `proc` is passed in, never re-read from
        self (a kill sets self.proc to None mid-read); poll, not select, so the fd number can't matter."""
        fd = proc.stdout.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        buf = b""
        while len(buf) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise GpuFault("timed out")
            if not poller.poll(left * 1000):
                raise GpuFault("timed out")
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                raise GpuFault("child closed its output")
            buf += chunk
        return buf

    def _read_frame(self, proc, deadline: float) -> tuple[bytes, bytes]:
        hdr = self._read_exact(proc, 8, deadline)
        magic, n = hdr[:4], struct.unpack("<I", hdr[4:])[0]
        if magic not in (VEC, ERR, RDY) or n > 1 << 20:
            raise GpuFault(f"garbled frame header {hdr!r}")
        return magic, self._read_exact(proc, n, deadline)

    def _kill(self) -> bool:
        """Kill the child and wait up to 10 s. Returns False if it did not die (K3: then the path goes OFF
        rather than start a second child beside one the driver still holds)."""
        proc, self.proc = self.proc, None
        if proc is None:
            return True
        t0, died = time.monotonic(), True
        try:
            proc.kill()
            proc.wait(timeout=10)
        except Exception as e:  # a child stuck in the driver may not die at once
            died = False
            self.log(f"[persMEM] embed-gpu: kill did not finish in {time.monotonic() - t0:.1f}s ({e})")
        self.last_kill = {"died": died, "seconds": round(time.monotonic() - t0, 2)}
        for f in (proc.stdin, proc.stdout):
            try:
                f.close()
            except Exception:
                pass
        return died

    def _strike(self, reason: str) -> None:
        """Kill the child, count a strike, restart in the background unless the path is now off."""
        died = self._kill()
        with self._st:
            now = self.wallclock()
            self.strikes += 1
            self.strike_times = [t for t in self.strike_times if now - t < self.strike_expiry] + [now]
            in_hour = sum(now - t < self.strike_window for t in self.strike_times)
            in_day = len(self.strike_times)
            self.last_reason = reason if died else (f"{reason}; the child did not die after SIGKILL and may keep a core"
                                                    " busy: a memory restart clears it")
            off = in_hour >= MAX_STRIKES or not died
            self.state = "disabled" if off else "down"
            delay = self.retry_s[min(in_day, len(self.retry_s)) - 1]
        self.log(f"[persMEM] embed-gpu: strike {in_hour}/{MAX_STRIKES} this hour ({self.strikes} in all): {reason}"
                 + ("; GPU path OFF until restart" if off else f"; restarting in {delay:.0f} s"))
        if not off:
            threading.Thread(target=self._restart_later, args=(delay,), name="embed-gpu-restart", daemon=True).start()

    def _restart_later(self, delay: float) -> None:
        """The next attempt after a kill or a failed start waits `delay` (RETRY_S by strikes today), so a GPU still
        busy with a killed child's work has time to drain; a deterministic fault still reaches OFF inside the hour."""
        time.sleep(delay)
        self._start()

    def _check_ir(self) -> str:
        """Verify every file .ov.sha256 lists; return the list file's own sha (the start record's IR id)."""
        listing = os.path.join(self.model_dir, ".ov.sha256")
        raw = open(listing, "rb").read()
        entries = [ln.split(None, 1) for ln in raw.decode().splitlines() if ln.strip()]
        if not entries:
            raise GpuFault("IR sha list is empty")
        for want, name in entries:
            h = hashlib.sha256()
            with open(os.path.join(self.model_dir, name.strip().lstrip("*")), "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != want:
                raise GpuFault(f"IR sha mismatch: {name.strip()}")
        return hashlib.sha256(raw).hexdigest()

    def _start(self) -> None:
        """Spawn, READY, canary. The start record is written before the state changes, so "ready"
        always has its record; a failure of any kind (a bug included) is a strike with its reason."""
        with self._st:
            if self.state in ("disabled", "off"):   # off: close() ran while a restart was pending
                return
            self.state = "starting"
        record = {"at": _now(), "outcome": "fail"}
        t0 = time.monotonic()
        failure = None
        try:
            record["ir_sha"] = self._check_ir()
            ref = json.load(open(os.path.join(self.model_dir, "reference.json"), encoding="utf-8"))
            os.makedirs(self.child_env.get("NEO_CACHE_DIR", self.home), exist_ok=True)
            self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=None, env=self.child_env, cwd=self.home, close_fds=True)
            magic, body = self._read_frame(self.proc, t0 + self.start_bound)
            if magic != RDY:
                raise GpuFault(f"expected READY, got {magic!r}")
            self.child_info = json.loads(body.decode("utf-8"))
            record.update(openvino=self.child_info.get("openvino"), devices=self.child_info.get("devices"))
            if not any(str(d).startswith("GPU") for d in self.child_info.get("devices", [])):
                raise GpuFault(f"no GPU in EXECUTION_DEVICES {self.child_info.get('devices')}")
            record["precision"] = self.child_info.get("precision")
            if self.child_info.get("precision") != "f32":  # the GPU plugin's default is f16 (NaN vectors in 0b)
                raise GpuFault(f"compiled precision is {self.child_info.get('precision')!r}, not f32")
            record["canary"] = self._canary(ref, t0)
            record["outcome"] = "ready"
        except Exception as e:
            failure = f"{type(e).__name__}: {e}"
            record["reason"] = failure
        record["start_s"] = round(time.monotonic() - t0, 2)
        record["intel_packages"] = self._intel_versions()
        self._record(record)
        if failure is not None:
            self._strike(f"start: {failure}")
            return
        with self._st:
            self.recycle_hold = ""
            self.recycle_wait_logged = False
        try:
            proc = self.proc
            rss, _ = self._child_mem(proc.pid, gpu=False) if proc is not None else (None, None)
            if self.recycle_rss_mb > 0 and rss is not None and rss > self.recycle_rss_mb:
                self._hold(f"RSS {rss:.0f} MB right after its start is over the {self.recycle_rss_mb:.0f} MB ceiling "
                           "(a new child would be too)")
        except Exception as e:  # a reading bug must not leave the path stuck in "starting"
            self.log(f"[persMEM] embed-gpu: start RSS check failed: {type(e).__name__}: {e}")
        with self._st:
            self.state = "ready"
            self.last_reason = ""
        self.log(f"[persMEM] embed-gpu: ready (canary {len(record['canary'])}/{len(record['canary'])}, "
                 f"router {self.router} tokens, start {record['start_s']:.1f}s)")

    def _canary(self, ref: dict, t0: float) -> list[dict]:
        """Embed the reference texts on the GPU and hold them to the torch vectors shipped with the IR."""
        prompt = self.model.prompts["document"]
        results = []
        if not self._gpu.acquire(timeout=max(0.0, t0 + self.start_bound - time.monotonic())):
            raise GpuFault("canary could not get the GPU lock")
        try:
            for text, want in zip(ref["texts"], ref["vectors"]):
                ids = self._ids(prompt + text)
                if ids is None or len(ids) > self.router:
                    raise GpuFault(f"canary text of {None if ids is None else len(ids)} tokens is over the router")
                got = np.asarray(self._call(ids, deadline=t0 + self.start_bound), dtype=np.float64)
                want = np.asarray(want, dtype=np.float64)
                c = float(got @ want / (np.linalg.norm(got) * np.linalg.norm(want)))
                nd = abs(float(np.linalg.norm(got) - np.linalg.norm(want)))
                r = {"tokens": int(len(ids)), "cos": c, "norm_diff": nd, "max_abs": float(np.abs(got - want).max())}
                results.append(r)
                if not (np.isfinite(c) and c >= CANARY_MIN_COS and nd <= CANARY_MAX_NORM_DIFF
                        and np.isfinite(r["max_abs"]) and r["max_abs"] <= CANARY_MAX_ABS):
                    raise GpuFault(f"canary failed: {r}")
        finally:
            self._gpu.release()
        return results

    def _intel_versions(self) -> dict:
        try:
            out = subprocess.run(["dpkg-query", "-W", "-f=${Package} ${Version}\n", *INTEL_PACKAGES],
                                 capture_output=True, text=True, timeout=10).stdout
            return dict(ln.split(" ", 1) for ln in out.splitlines() if " " in ln)
        except Exception as e:
            return {"error": str(e)[:200]}

    def _record(self, record: dict) -> None:
        """One JSON line per start in HOME/starts.jsonl: the journal rotates, this does not (S5)."""
        try:
            with open(os.path.join(self.home, "starts.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
        except OSError as e:
            self.log(f"[persMEM] embed-gpu: could not write the start record ({e})")
