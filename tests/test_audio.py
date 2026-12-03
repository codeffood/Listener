import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import av
import numpy as np
from fastapi.testclient import TestClient

from core.audio import extract_wav, stretch_wav
from main import app


def read_wav(content):
    with wave.open(io.BytesIO(content), "rb") as wav:
        return wav.getframerate(), np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "source.wav"
        self.samples = (np.sin(np.arange(160000) * 2 * np.pi * 440 / 16000) * 12000).astype("<i2")
        with wave.open(str(self.path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(self.samples.tobytes())

    def test_pcm_cut_is_sample_accurate_at_start_middle_and_end(self):
        for start, end in [(0, 1), (0.123, 0.987), (4.125, 6.75), (9.5, 10)]:
            with self.subTest(start=start, end=end):
                rate, samples = read_wav(extract_wav(self.path, start, end))
                self.assertEqual(rate, 16000)
                np.testing.assert_array_equal(samples, self.samples[round(start * rate):round(end * rate)])

    def test_invalid_interval(self):
        for start, end in [(-1, 1), (2, 1), (0, float("nan")), (20, 21)]:
            with self.assertRaises(ValueError):
                extract_wav(self.path, start, end)

    def test_stereo_48khz_resampling_keeps_duration_and_seek_alignment(self):
        path = self.root / "stereo.wav"
        mono = (np.sin(np.arange(480000) * 2 * np.pi * 440 / 48000) * 12000).astype("<i2")
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes(np.column_stack((mono, mono)).tobytes())
        rate, samples = read_wav(extract_wav(path, 4.125, 6.75))
        self.assertEqual(len(samples), round(2.625 * rate))
        _, full = read_wav(extract_wav(path, 0, 10))
        expected = full[round(4.125 * rate):round(6.75 * rate)]
        np.testing.assert_array_equal(samples, expected)

    def test_settings_reject_negative_boundary_parameters(self):
        response = TestClient(app).post("/api/settings", json={"seek_start_offset": -1})
        self.assertEqual(response.status_code, 422)

    def test_high_quality_keeps_stereo_native_rate_and_samples(self):
        path = self.root / "stereo.wav"
        mono = (np.sin(np.arange(144000) * 2 * np.pi * 440 / 48000) * 12000).astype("<i2")
        stereo = np.column_stack((mono, -mono))
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(2); wav.setsampwidth(2); wav.setframerate(48000)
            wav.writeframes(stereo.tobytes())
        content = extract_wav(path, 1, 2, high_quality=True)
        with wave.open(io.BytesIO(content), "rb") as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels()), (48000, 2))
            result = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").reshape(-1, 2)
        np.testing.assert_array_equal(result, stereo[48000:96000])

    def test_tempo_duration_and_pitch_not_resampling(self):
        content = self.path.read_bytes()
        self.assertEqual(stretch_wav(content, 1), content)
        for speed in (0.5, 0.8, 1.2, 2.0):
            with self.subTest(speed=speed):
                rate, samples = read_wav(stretch_wav(content, speed))
                self.assertEqual(len(samples), round(len(self.samples) / speed))
                center = samples[rate:2 * rate] if len(samples) > 2 * rate else samples
                spectrum = np.abs(np.fft.rfft(center * np.hanning(len(center))))
                frequency = np.fft.rfftfreq(len(center), 1 / rate)[np.argmax(spectrum)]
                self.assertAlmostEqual(frequency, 440, delta=3)
                self.assertGreater(np.sqrt(np.mean(samples.astype(float) ** 2)), 1000)

    def test_tempo_preserves_stereo_and_rejects_invalid_speed(self):
        for speed in (0, 0.4, 2.1, float('nan')):
            with self.assertRaises(ValueError):
                stretch_wav(self.path.read_bytes(), speed)
        with wave.open(io.BytesIO(extract_wav(self.path, 0, 1, True)), "rb") as wav:
            self.assertEqual(wav.getframerate(), 16000)
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            wav.setnchannels(2); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(np.column_stack((self.samples[:64000], self.samples[:64000])).tobytes())
        with wave.open(io.BytesIO(stretch_wav(output.getvalue(), 0.8)), 'rb') as wav:
            self.assertEqual(wav.getnchannels(), 2)
            self.assertEqual(wav.getnframes(), 80000)
            result = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').reshape(-1, 2)
            np.testing.assert_array_equal(result[:, 0], result[:, 1])

    def test_slow_tempo_preserves_audible_head_and_tail(self):
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(self.samples[:32000].tobytes())
        for speed in (0.5, 0.8):
            rate, samples = read_wav(stretch_wav(output.getvalue(), speed))
            for region in (samples[:rate // 10], samples[-rate // 10:]):
                self.assertGreater(np.sqrt(np.mean(region.astype(float) ** 2)), 1000)

    def test_endpoint_renders_speed_and_validates_rate(self):
        self.path.with_suffix('.json').write_text('[{"start":1,"end":3,"text":"Sentence."}]')
        with patch('api.files.UPLOAD_DIR', self.root), patch('api.files.load_settings', return_value={'seek_start_offset': 0}):
            client = TestClient(app)
            response = client.get('/api/files/segment/source.wav/0?speed=0.8&high_quality=true')
            self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else '')
            rate, samples = read_wav(response.content)
            self.assertEqual(len(samples), round(2 / 0.8 * rate))
            self.assertEqual(client.get('/api/files/segment/source.wav/0?speed=0.1').status_code, 422)

    def test_mp3_and_aac_clip_do_not_lose_codec_seek_preroll(self):
        for suffix, codec in [(".mp3", "libmp3lame"), (".m4a", "aac")]:
            with self.subTest(codec=codec):
                path = self.root / ("encoded" + suffix)
                with av.open(str(path), "w") as output:
                    stream = output.add_stream(codec, rate=16000)
                    stream.layout = "mono"
                    stream.bit_rate = 64000
                    frame = av.AudioFrame.from_ndarray(self.samples.reshape(1, -1), format="s16", layout="mono")
                    frame.sample_rate = 16000
                    for packet in stream.encode(frame):
                        output.mux(packet)
                    for packet in stream.encode(None):
                        output.mux(packet)
                rate, samples = read_wav(extract_wav(path, 4.125, 6.75))
                self.assertEqual(len(samples), round(2.625 * rate))
                # Compare the seeked clip to a full decode using the same timeline.
                _, full = read_wav(extract_wav(path, 0, 9))
                expected = full[round(4.125 * rate):round(6.75 * rate)]
                self.assertEqual(len(samples), len(expected))
                self.assertLess(float(np.mean(np.abs(samples.astype(float) - expected))), 10)

    def test_local_clip_endpoint_uses_safe_cached_boundaries(self):
        cache = [{"id": 0, "start": 1, "end": 3, "text": "First sentence."},
                 {"id": 1, "start": 3, "end": 5, "text": "Second sentence."}]
        self.path.with_suffix(".json").write_text(json.dumps(cache), encoding="utf-8")
        with patch("api.files.UPLOAD_DIR", self.root), \
                patch("api.files.load_settings", return_value={"seek_start_offset": 0.5}):
            client = TestClient(app)
            response = client.get("/api/files/segment/source.wav/1")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "audio/wav")
            rate, samples = read_wav(response.content)
            np.testing.assert_array_equal(samples, self.samples[3 * rate:5 * rate])
            self.assertEqual(client.get("/api/files/segment/source.wav/2").status_code, 400)

    def test_archived_local_retranscription_clears_both_caches(self):
        uploads = self.root / "uploads"
        archive = self.root / "archive"
        uploads.mkdir()
        archive.mkdir()
        archived = archive / "source.wav"
        archived.write_bytes(self.path.read_bytes())
        for directory in (uploads, archive):
            (directory / "source.json").write_text("[]", encoding="utf-8")
        with patch("api.files.UPLOAD_DIR", uploads), patch("api.files.ARCHIVE_DIR", archive):
            response = TestClient(app).delete("/api/files/transcribe/source.wav/clear")
        self.assertEqual(response.status_code, 200)
        self.assertFalse((uploads / "source.json").exists())
        self.assertFalse((archive / "source.json").exists())

    def test_nas_clip_downloads_source_only_once(self):
        cache = self.root / "nas.json"
        cache.write_text(json.dumps([{"start": 1, "end": 2, "text": "Sentence."}]), encoding="utf-8")
        nas = {"url": "http://test.invalid", "username": "test", "password": "test"}
        with patch("api.webdav._get_nas", return_value=nas), \
                patch("api.webdav._nas_cache_path", return_value=cache), \
                patch("api.webdav.NAS_CACHE_DIR", self.root / "nas"), \
                patch("api.webdav.wdav.download_bytes", return_value=self.path.read_bytes()) as download, \
                patch("api.webdav.load_settings", return_value={"seek_start_offset": 0}):
            client = TestClient(app)
            url = "/api/webdav/nas/segment?nas_idx=0&path=/source.wav&segment_id=0"
            self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(client.get(url).status_code, 200)
            download.assert_called_once()
            self.assertEqual(client.post("/api/webdav/nas/transcribe/clear", json={"nas_idx": 0, "path": "/source.wav"}).status_code, 200)
            self.assertFalse(cache.exists())
            self.assertFalse(list((self.root / "nas" / "audio").iterdir()))


if __name__ == "__main__":
    unittest.main()