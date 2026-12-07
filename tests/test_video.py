import io
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import av
import numpy as np
from fastapi.testclient import TestClient

from core.video import sentence_video, _render
from main import app


def create_video(path, duration=4):
    """Frame color changes once a second; a 440 Hz tone checks pitch."""
    with av.open(str(path), 'w') as output:
        picture = output.add_stream('libx264', rate=10)
        picture.width = 160; picture.height = 90; picture.pix_fmt = 'yuv420p'
        picture.options = {'preset': 'ultrafast', 'crf': '18'}
        sound = output.add_stream('aac', rate=48000)
        sound.layout = 'mono'
        for index in range(duration * 10):
            pixels = np.full((90, 160, 3), 30 + (index // 10 % 5) * 40, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
            frame.pts = index; frame.time_base = Fraction(1, 10)
            for packet in picture.encode(frame): output.mux(packet)
        for packet in picture.encode(): output.mux(packet)
        samples = (np.sin(np.arange(duration * 48000) * 2 * np.pi * 440 / 48000) * 0.4).astype('float32')
        for index in range(0, len(samples), 1024):
            frame = av.AudioFrame.from_ndarray(samples[index:index + 1024].reshape(1, -1), format='fltp', layout='mono')
            frame.sample_rate = 48000; frame.pts = index; frame.time_base = Fraction(1, 48000)
            for packet in sound.encode(frame): output.mux(packet)
        for packet in sound.encode(): output.mux(packet)


class VideoTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'sample.video.mp4'
        create_video(self.path)
        self.segments = [{'start': 1, 'end': 2, 'text': 'One sentence.'},
                         {'start': 2.1, 'end': 3.5, 'text': 'Next sentence.'}]
        self.path.with_suffix('.json').write_text(json.dumps(self.segments))
        self.addCleanup(_render.cache_clear)

    def test_picture_sound_timeline_and_pitch_at_three_speeds(self):
        for speed in (0.5, 1, 2):
            with self.subTest(speed=speed):
                content = sentence_video(self.path, self.segments, 0, 0, speed)
                with av.open(io.BytesIO(content)) as video:
                    self.assertEqual(video.streams.video[0].codec_context.name, 'h264')
                    self.assertEqual(video.streams.audio[0].codec_context.name, 'aac')
                    self.assertAlmostEqual(video.duration / av.time_base, 1 / speed, delta=0.07)
                    frames = list(video.decode(video=0))
                    self.assertGreater(len(frames), 0)
                    self.assertTrue(all(abs(frame.to_ndarray(format='rgb24').mean() - 70) < 5 for frame in frames))
                    self.assertAlmostEqual(float(frames[0].pts * frames[0].time_base), 0, delta=0.01)
                with av.open(io.BytesIO(content)) as audio:
                    samples = np.concatenate([frame.to_ndarray().reshape(-1) for frame in audio.decode(audio=0)])
                    rate = audio.streams.audio[0].codec_context.sample_rate
                    # AAC encoder adds at most one final frame of padding.
                    self.assertAlmostEqual(len(samples) / rate, 1 / speed, delta=0.05)
                    center = samples[rate // 10:-rate // 10]
                    spectrum = np.abs(np.fft.rfft(center * np.hanning(len(center))))
                    frequency = np.fft.rfftfreq(len(center), 1 / rate)[np.argmax(spectrum)]
                    self.assertAlmostEqual(frequency, 440, delta=5)

    def test_same_clip_reuses_bounded_memory_cache_and_changed_file_invalidates(self):
        first = sentence_video(self.path, self.segments, 0, 0)
        self.assertEqual(sentence_video(self.path, self.segments, 0, 0), first)
        self.assertEqual(_render.cache_info().hits, 1)
        stat = self.path.stat()
        import os
        os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
        sentence_video(self.path, self.segments, 0, 0)
        self.assertEqual(_render.cache_info().misses, 2)
        self.assertEqual(_render.cache_info().maxsize, 8)

    def test_invalid_speed_and_sentence(self):
        for speed in (0.4, 2.1, float('nan')):
            with self.assertRaises(ValueError): sentence_video(self.path, self.segments, 0, 0, speed)
        with self.assertRaises(ValueError): sentence_video(self.path, self.segments, 4, 0)

    def test_seek_after_keyframe_preroll_uses_requested_picture(self):
        create_video(self.path, duration=6)
        content = sentence_video(self.path, [{'start': 3.1, 'end': 3.9}], 0, 0, 0.8)
        with av.open(io.BytesIO(content)) as video:
            frames = list(video.decode(video=0))
            self.assertEqual(len(frames), 10)
            self.assertTrue(all(abs(frame.to_ndarray(format='rgb24').mean() - 150) < 5 for frame in frames))
            self.assertAlmostEqual(video.duration / av.time_base, 1, delta=0.07)

    def test_audio_only_source_does_not_silently_generate_fake_picture(self):
        import wave
        path = self.root / 'sound.wav'
        with wave.open(str(path), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\0\0' * 48000)
        with self.assertRaisesRegex(ValueError, '同时包含画面和音频'):
            sentence_video(path, self.segments, 0, 0)

    def test_local_endpoint_video_and_audio_share_boundaries(self):
        with patch('api.files.UPLOAD_DIR', self.root), patch('api.files.load_settings', return_value={'seek_start_offset': 0}):
            client = TestClient(app)
            url = '/api/files/segment/sample.video.mp4/0'
            video = client.get(url + '?video=true&speed=0.5')
            self.assertEqual(video.status_code, 200, video.text if video.status_code != 200 else '')
            self.assertEqual(video.headers['content-type'], 'video/mp4')
            audio = client.get(url + '?speed=0.5&high_quality=true')
            self.assertEqual(audio.status_code, 200)
            self.assertEqual(audio.headers['content-type'], 'audio/wav')
            self.assertEqual(client.get(url + '?video=true&speed=3').status_code, 422)

    def test_nas_video_endpoint_reuses_media_and_never_changes_remote(self):
        cache = self.root / 'nas/0'
        cache.mkdir(parents=True)
        (cache / 'sample.video.json').write_text(json.dumps(self.segments))
        nas = {'url': 'http://nas.invalid', 'username': 'test', 'password': ''}
        settings = {'nas_list': [nas], 'seek_start_offset': 0}
        with patch('api.webdav.load_settings', return_value=settings), \
             patch('api.webdav.NAS_CACHE_DIR', self.root / 'nas'), \
             patch('api.webdav.wdav.download_bytes', return_value=self.path.read_bytes()) as download:
            client = TestClient(app)
            url = '/api/webdav/nas/segment?nas_idx=0&path=/sample.video.mp4&segment_id=0'
            self.assertEqual(client.get(url + '&video=true').headers['content-type'], 'video/mp4')
            self.assertEqual(client.get(url).headers['content-type'], 'audio/wav')
            self.assertEqual(download.call_count, 1)

    def test_archived_video_uses_original_segment_cache(self):
        archive = self.root / 'archive'
        archive.mkdir()
        self.path.rename(archive / self.path.name)
        self.path.with_suffix('.json').rename(archive / 'sample.video.json')
        with patch('api.files.UPLOAD_DIR', self.root), patch('api.files.ARCHIVE_DIR', archive), \
             patch('api.files.load_settings', return_value={'seek_start_offset': 0}):
            response = TestClient(app).get('/api/files/segment/sample.video.mp4/0?video=true')
            self.assertEqual(response.status_code, 200)


if __name__ == '__main__':
    unittest.main()