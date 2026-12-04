"""Opt-in real speech excerpt test, isolated cache/audio, no production writes.

Run inside a staged image with one original audio mount at /sample/source.mp3
and preloaded model cache. It extracts only the reported 35.48–65.32s interval,
not a full new transcription of the production file.
"""
from pathlib import Path
import tempfile

from core.audio import extract_wav
from core.transcriber import transcribe
from core.segmentation import SEGMENTATION_VERSION


def main():
    with tempfile.TemporaryDirectory(prefix='listener-long-sample-') as directory:
        path = Path(directory) / 'excerpt.wav'
        path.write_bytes(extract_wav(Path('/sample/source.mp3'), 35.48, 65.32))
        result = transcribe(str(path), model_name='small.en', min_duration=5,
                            max_duration=5, merge_threshold=1, end_padding=0.15)
        assert result
        for seg in result:
            duration = seg['speech_end'] - seg['speech_start']
            print(f"SEGMENT {seg['id']+1}: {duration:.3f}s {seg['text']}", flush=True)
        assert len(result) >= 3, 'Reported long dialogue still not split'
        assert max(s['speech_end'] - s['speech_start'] for s in result) < 20, 'Giant excerpt retained'
        assert all(s['segmentation_version'] == SEGMENTATION_VERSION for s in result)
        assert all(s.get('words') for s in result)
        print('REAL_REPORTED_EXCERPT_SPLIT_WORDS_OK_NO_PRODUCTION_WRITES', flush=True)


if __name__ == '__main__':
    main()