"""Deterministic, read-only explanations of saved AI boundaries (no LLM call)."""
from core.ai_review import normalize, prepare


def mapped_ranges(record):
    """Recover immutable ranges for old saved previews, without guessing timing."""
    before = record.get('before', [])
    candidate = record.get('candidate', [])
    payload, _ = prepare(before, record['target_duration'])
    units = payload['units']
    old_ranges = payload['current_segments']
    new_ranges = []
    cursor = 0
    for seg in candidate:
        start = cursor
        text = normalize(seg['text'])
        parts = []
        while cursor < len(units):
            parts.append(units[cursor]['text'])
            cursor += 1
            joined = normalize(' '.join(parts))
            if joined == text:
                break
            if len(joined) >= len(text):
                raise ValueError('Cannot map saved preview to original units')
        if normalize(' '.join(parts)) != text:
            raise ValueError('Cannot map saved preview to original units')
        new_ranges.append({'start_unit_id': start, 'end_unit_id': cursor-1})
    if cursor != len(units):
        raise ValueError('Saved preview does not cover the transcript')
    return payload, new_ranges


def presentation(record):
    before = record['before']
    candidate = record['candidate']
    payload, new_ranges = mapped_ranges(record)
    units = payload['units']
    old_ranges = payload['current_segments']

    # Shared ends partition the two lists into corresponding blocks. One shared
    # scroll container can now display each old block alongside its new block.
    shared = sorted({r['end_unit_id'] for r in old_ranges}
                    & {r['end_unit_id'] for r in new_ranges})
    rows = []
    start = 0
    counts = {'unchanged': 0, 'merge': 0, 'split': 0, 'resegment': 0}
    old_cuts = {r['end_unit_id']: i for i, r in enumerate(old_ranges[:-1])}
    new_cuts = {r['end_unit_id']: i for i, r in enumerate(new_ranges[:-1])}
    def boundary(cut, index):
        return {'left_number': index+1, 'right_number': index+2,
                'left_text': ' '.join(u['text'] for u in units[max(0, cut-3):cut+1]),
                'right_text': ' '.join(u['text'] for u in units[cut+1:cut+5])}
    def item(seg, index):
        return {'number': index+1, 'text': seg['text'], 'start': seg['start'], 'end': seg['end']}
    for end in shared:
        old_indices = [i for i, r in enumerate(old_ranges) if start <= r['start_unit_id'] <= end]
        new_indices = [i for i, r in enumerate(new_ranges) if start <= r['start_unit_id'] <= end]
        old = [item(before[i], i) for i in old_indices]
        new = [item(candidate[i], i) for i in new_indices]
        kind = ('unchanged' if len(old) == len(new) == 1 else 'merge' if len(new) == 1
                else 'split' if len(old) == 1 else 'resegment')
        counts[kind] += 1
        rows.append({'id': len(rows), 'kind': kind, 'before': old, 'candidate': new,
                     'start': units[start]['start'], 'end': units[end]['end'],
                     'removed_boundaries': [boundary(cut, old_cuts[cut]) for cut in old_cuts
                                            if start <= cut < end and cut not in new_cuts],
                     'added_boundaries': [boundary(cut, new_cuts[cut]) for cut in new_cuts
                                          if start <= cut < end and cut not in old_cuts]})
        start = end + 1

    warnings = []
    for w in record.get('warnings', []):
        first, last = w['start_unit_id'], w['end_unit_id']
        group = units[first:last+1]
        original_numbers = sorted({u['source_segment']+1 for u in group})
        new_numbers = [i+1 for i, r in enumerate(new_ranges)
                       if r['start_unit_id'] <= last and r['end_unit_id'] >= first]
        row_id = next(row['id'] for row in rows
                      if any(seg['number'] in new_numbers for seg in row['candidate']))
        warnings.append({'original_numbers': original_numbers, 'candidate_numbers': new_numbers,
                         'row_id': row_id, 'start': group[0]['start'], 'end': group[-1]['end'],
                         'phrase': ' '.join(u['text'] for u in group), 'reason': w['reason'],
                         'label': ('疑似重复词，请试听确认后再手工修正'
                                   if 'repetition' in w['reason'].lower() else '疑似文字问题，请试听确认'),
                         'context': ' '.join(before[i-1]['text'] for i in original_numbers)})
    return {'rows': rows, 'warnings': warnings, 'counts': counts}