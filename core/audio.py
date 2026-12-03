"""Local waveform edge refinement and sample-accurate sentence clips.

PyAV and NumPy are already dependencies of faster-whisper. High-quality tempo
rendering uses the existing ffmpeg/Rubber Band installation on the server.
"""
import io
import math
import wave
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import av
import numpy as np

SAMPLE_RATE = 16000
EDGE_WINDOW = 0.35


def refine_segment_edges(segments: list, audio: np.ndarray) -> None:
    """Move edges to nearby quiet frames, without crossing adjacent speech.

    This is conservative silence refinement, not forced alignment: if no quiet
    frame exists nearby, retain the Whisper/cue edge rather than guess a cut.
    """
    frame_size = 160  # 10 ms
    usable = len(audio) // frame_size * frame_size
    if not usable or not segments:
        return
    frames = audio[:usable].reshape(-1, frame_size)
    rms = np.sqrt(np.mean(frames.astype(np.float32) ** 2, axis=1))
    raw_edges = [(s["start"], s["end"]) for s in segments]

    def quiet_edge(edge, lower, upper, direction):
        first = max(0, math.ceil(lower * 100))
        last = min(len(rms), math.floor(upper * 100))
        if last <= first:
            return edge
        local = rms[first:last]
        threshold = max(0.0005, min(0.003, float(np.percentile(local, 85)) * 0.12))
        pairs = np.flatnonzero((local[:-1] <= threshold) & (local[1:] <= threshold))
        if not len(pairs):
            return edge
        times = (first + pairs + 1) / 100
        preferred = times[times <= edge] if direction < 0 else times[times >= edge]
        if not len(preferred):
            return edge
        return float(preferred[np.argmin(np.abs(preferred - edge))])

    duration = len(audio) / SAMPLE_RATE
    for i, seg in enumerate(segments):
        start, end = raw_edges[i]
        previous_end = raw_edges[i - 1][1] if i else 0.0
        next_start = raw_edges[i + 1][0] if i + 1 < len(segments) else duration
        seg["start"] = quiet_edge(start, max(0, start - EDGE_WINDOW, previous_end), start, -1)
        seg["end"] = quiet_edge(end, end, min(duration, end + EDGE_WINDOW, next_start), 1)


def extract_wav(audio_path: Path, start: float, end: float, high_quality: bool = False) -> bytes:
    """Decode a bounded interval with original timestamps, then cut PCM samples.

    Seeking starts before the requested edge for codec preroll. Trimming uses
    decoded frame PTS (not byte/character ratios), so MP3/AAC seek granularity
    cannot drop the first words. WAV clips naturally end at the requested edge.
    """
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("Invalid audio interval")
    chunks = []
    with av.open(str(audio_path)) as container:
        stream = container.streams.audio[0]
        rate = (stream.codec_context.sample_rate or 48000) if high_quality else SAMPLE_RATE
        channels = 2 if high_quality and stream.codec_context.channels >= 2 else 1
        origin = float(stream.start_time * stream.time_base) if stream.start_time is not None else 0.0
        seek_time = max(origin, origin + start - 2.0)
        if start > 2:
            container.seek(int(seek_time / stream.time_base), stream=stream, backward=True)
        resampler = av.AudioResampler(format="s16", layout="stereo" if channels == 2 else "mono", rate=rate)
        finished = False
        for frame in container.decode(stream):
            for pcm in resampler.resample(frame):
                if pcm.pts is None:
                    raise ValueError("Audio frame has no timestamp")
                frame_start = float(pcm.pts * pcm.time_base) - origin
                first = max(0, math.ceil((start - frame_start) * rate - 1e-6))
                last = min(pcm.samples, math.ceil((end - frame_start) * rate - 1e-6))
                if last > first:
                    chunks.append(pcm.to_ndarray().reshape(-1)[first * channels:last * channels].tobytes())
                if frame_start + pcm.samples / rate >= end:
                    finished = True
                    break
            if finished:
                break
        if not finished:
            for pcm in resampler.resample(None):
                frame_start = float(pcm.pts * pcm.time_base) - origin
                first = max(0, math.ceil((start - frame_start) * rate - 1e-6))
                last = min(pcm.samples, math.ceil((end - frame_start) * rate - 1e-6))
                if last > first:
                    chunks.append(pcm.to_ndarray().reshape(-1)[first * channels:last * channels].tobytes())
    if not chunks:
        raise ValueError("Requested interval contains no audio")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"".join(chunks))
    return output.getvalue()


def segment_interval(segments: list, segment_id: int, start_offset: float = 0.1) -> tuple:
    """Use cached boundaries, with conservative compatibility for older caches."""
    if segment_id < 0 or segment_id >= len(segments):
        raise ValueError("Sentence does not exist")
    seg = segments[segment_id]
    lower = seg.get("start_limit")
    if lower is None:
        lower = min(segments[segment_id - 1]["end"], seg["start"]) if segment_id else 0.0
    start = max(0.0, lower, seg["start"] - max(0.0, start_offset))
    end = seg["end"]
    if segment_id + 1 < len(segments):
        end = min(end, segments[segment_id + 1]["start"])
    if seg.get("end_limit") is not None:
        end = min(end, seg["end_limit"])
    if end <= start:
        raise ValueError("Invalid sentence timestamps; transcribe this file again")
    return start, end


@lru_cache(maxsize=32)
def _cached_clip(path: str, modified: int, size: int, start: float, end: float,
                 speed: float = 1.0, high_quality: bool = False) -> bytes:
    return stretch_wav(extract_wav(Path(path), start, end, high_quality), speed)


def sentence_clip(path: Path, segments: list, segment_id: int, offset: float,
                  speed: float = 1.0, high_quality: bool = False) -> bytes:
    if not math.isfinite(speed) or not 0.5 <= speed <= 2:
        raise ValueError("Playback speed must be between 0.5 and 2.0")
    start, end = segment_interval(segments, segment_id, offset)
    stat = path.stat()
    return _cached_clip(str(path.resolve()), stat.st_mtime_ns, stat.st_size, start, end, speed, high_quality)


def _pcm_wav(pcm: bytes, rate: int, channels: int) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return output.getvalue()


@lru_cache(maxsize=1)
def _tempo_renderer() -> tuple:
    executable = shutil.which("ffmpeg")
    if not executable:
        return None, "atempo"
    filters = subprocess.run([executable, "-hide_banner", "-filters"], capture_output=True,
                             text=True, timeout=10, check=True).stdout
    return executable, "rubberband" if "rubberband" in filters else "atempo"


def stretch_wav(content: bytes, speed: float) -> bytes:
    """Offline time stretching: retain pitch, preroll/tail and native channels.

    120ms silence around a clip gives the stretch window room to settle; it is
    trimmed afterward. Exact sample duration avoids drift in progress/EOF.
    Use PyAV atempo only where a developer machine has no ffmpeg executable.
    """
    if not math.isfinite(speed) or not 0.5 <= speed <= 2:
        raise ValueError("Invalid playback speed")
    if speed == 1:
        return content
    with wave.open(io.BytesIO(content), "rb") as wav:
        rate, channels, samples = wav.getframerate(), wav.getnchannels(), wav.getnframes()
        if wav.getsampwidth() != 2:
            raise ValueError("Tempo renderer requires 16-bit PCM")
        pcm = wav.readframes(samples)
    padding = round(rate * 0.12)
    padded = _pcm_wav(b"\0" * (padding * channels * 2) + pcm + b"\0" * (padding * channels * 2), rate, channels)
    executable, renderer = _tempo_renderer()
    if executable:
        filter_text = (f"rubberband=tempo={speed:.6f}:pitch=1:transients=mixed:detector=soft:formant=preserved:pitchq=quality"
                       if renderer == "rubberband" else f"atempo={speed:.6f}")
        try:
            process = subprocess.run([executable, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-i", "pipe:0", "-af", filter_text, "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", str(rate), "-ac", str(channels), "pipe:1"], input=padded,
                capture_output=True, timeout=max(30, min(180, samples / rate * 3)))
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Audio tempo rendering timed out; try a shorter sentence") from exc
        if process.returncode:
            raise ValueError("Audio tempo rendering failed: " + process.stderr.decode(errors="replace")[:300])
        stretched = process.stdout
    else:
        # Developer fallback uses the already installed libavfilter, never
        # browser playbackRate and never resamples to change pitch.
        chunks = []
        with av.open(io.BytesIO(padded)) as container:
            graph = av.filter.Graph()
            source = None
            sink = None
            for frame in container.decode(audio=0):
                if source is None:
                    source = graph.add("abuffer", f"sample_rate={rate}:sample_fmt={frame.format.name}:time_base={frame.time_base}:channel_layout={frame.layout.name}")
                    tempo = graph.add("atempo", str(speed))
                    output = graph.add("aformat", f"sample_fmts=s16:sample_rates={rate}:channel_layouts={'stereo' if channels == 2 else 'mono'}")
                    sink = graph.add("abuffersink")
                    source.link_to(tempo); tempo.link_to(output); output.link_to(sink)
                    graph.configure()
                source.push(frame)
                while True:
                    try:
                        chunks.append(sink.pull().to_ndarray().tobytes())
                    except (av.error.BlockingIOError, av.error.EOFError):
                        break
            if source:
                source.push(None)
                while True:
                    try:
                        chunks.append(sink.pull().to_ndarray().tobytes())
                    except (av.error.BlockingIOError, av.error.EOFError):
                        break
        stretched = b"".join(chunks)
    start = round(padding / speed) * channels * 2
    size = round(samples / speed) * channels * 2
    result = stretched[start:start + size]
    # Filter flushing may differ by a few samples across libav versions.
    result += b"\0" * max(0, size - len(result))
    return _pcm_wav(result, rate, channels)