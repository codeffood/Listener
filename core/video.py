"""Bounded, browser-compatible video repeats using the existing PyAV stack.

Render picture and pitch-preserved sound onto the same clip timeline. Never use
an MP3 sibling or estimate a cut from text length. Cache only in bounded memory.
"""
import io
import math
import wave
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

import av
import numpy as np

from core.audio import extract_wav, segment_interval, stretch_wav


@lru_cache(maxsize=8)
def _render(path: str, modified: int, size: int, start: float, end: float,
            speed: float) -> bytes:
    with av.open(path) as source:
        if not source.streams.video or not source.streams.audio:
            raise ValueError("视频复读需要同时包含画面和音频")
        video = source.streams.video[0]
        audio = source.streams.audio[0]
        origin = (source.start_time or 0) / av.time_base
        audio_origin = float(audio.start_time * audio.time_base) if audio.start_time is not None else origin
        audio_start = start + origin - audio_origin
        audio_end = end + origin - audio_origin
        if audio_end <= 0:
            raise ValueError("本句时间范围内没有音频")
        sound = extract_wav(Path(path), max(0, audio_start), audio_end, high_quality=True)
        with wave.open(io.BytesIO(sound), 'rb') as wav:
            rate, channels = wav.getframerate(), wav.getnchannels()
            pcm = wav.readframes(wav.getnframes())
        # Delayed audio tracks need silence, not an independently shifted clock.
        if audio_start < 0:
            pcm = b'\0' * (round(-audio_start * rate) * channels * 2) + pcm
        expected = round((end - start) * rate) * channels * 2
        pcm = (pcm + b'\0' * max(0, expected - len(pcm)))[:expected]
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as wav:
            wav.setnchannels(channels); wav.setsampwidth(2); wav.setframerate(rate)
            wav.writeframes(pcm)
        sound = stretch_wav(buffer.getvalue(), speed)
        with wave.open(io.BytesIO(sound), 'rb') as wav:
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').reshape(-1, channels)

        duration = (end - start) / speed
        fps = min(30, max(1, round(float(video.average_rate or 25))))
        scale = min(1, 1280 / video.width, 720 / video.height)
        width = max(2, int(video.width * scale) // 2 * 2)
        height = max(2, int(video.height * scale) // 2 * 2)
        if start > 2:
            source.seek(int(max(origin, origin + start - 2) / video.time_base), stream=video, backward=True)
        frames = iter(source.decode(video))

        def next_timed():
            for frame in frames:
                if frame.pts is not None:
                    return frame, float(frame.pts * frame.time_base) - origin
            return None

        following = next_timed()
        if following is None:
            raise ValueError("无法读取视频画面")
        picture = following[0]
        output = io.BytesIO()
        # Blob playback fetches the complete clip. faststart requires reopening
        # a filesystem path during muxer close and cannot be used with BytesIO.
        with av.open(output, mode='w', format='mp4') as target:
            picture_stream = target.add_stream('libx264', rate=fps)
            picture_stream.width, picture_stream.height = width, height
            picture_stream.pix_fmt = 'yuv420p'
            picture_stream.options = {'preset': 'veryfast', 'crf': '21'}
            sound_stream = target.add_stream('aac', rate=rate)
            sound_stream.layout = 'stereo' if channels == 2 else 'mono'
            sound_stream.bit_rate = 128000
            for index in range(math.ceil(duration * fps)):
                source_time = start + index / fps * speed
                while following is not None and following[1] <= source_time + 1e-6:
                    picture = following[0]
                    following = next_timed()
                frame = picture.reformat(width=width, height=height, format='yuv420p')
                # reformat can return the same frame; do not mutate source PTS.
                frame = av.VideoFrame.from_ndarray(frame.to_ndarray(), format='yuv420p')
                frame.pts = index; frame.time_base = Fraction(1, fps)
                for packet in picture_stream.encode(frame): target.mux(packet)
            for packet in picture_stream.encode(): target.mux(packet)
            resampler = av.AudioResampler(format='fltp', layout=sound_stream.layout, rate=rate)
            for index in range(0, len(samples), 1024):
                frame = av.AudioFrame.from_ndarray(samples[index:index + 1024].reshape(1, -1),
                    format='s16', layout=sound_stream.layout.name)
                frame.sample_rate = rate; frame.pts = index; frame.time_base = Fraction(1, rate)
                for converted in resampler.resample(frame):
                    for packet in sound_stream.encode(converted): target.mux(packet)
            for converted in resampler.resample(None):
                for packet in sound_stream.encode(converted): target.mux(packet)
            for packet in sound_stream.encode(): target.mux(packet)
        return output.getvalue()


def sentence_video(path: Path, segments: list, segment_id: int, offset: float,
                   speed: float = 1.0) -> bytes:
    if not math.isfinite(speed) or not 0.5 <= speed <= 2:
        raise ValueError("Playback speed must be between 0.5 and 2.0")
    start, end = segment_interval(segments, segment_id, offset)
    stat = path.stat()
    try:
        return _render(str(path.resolve()), stat.st_mtime_ns, stat.st_size, start, end, speed)
    except av.error.FFmpegError as exc:
        raise ValueError("视频片段编码失败，请确认视频可解码：" + str(exc)) from exc