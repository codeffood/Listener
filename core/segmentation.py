"""Conservative long-utterance splitting at timed clause/turn boundaries.

No character-ratio timing and no fixed-second slicing. Punctuation is evidence,
not a prerequisite. spaCy parsing is heuristic (not speaker diarization); when
no credible boundary exists, retain the utterance and expose a review flag.
"""
import re

SEGMENTATION_VERSION = 3
CLAUSE_DEPS = {'ROOT', 'conj', 'parataxis', 'advcl', 'ccomp'}
SUBJECT_DEPS = {'nsubj', 'nsubjpass', 'expl'}
TURN_MARKERS = {'yeah', 'yes', 'well', 'okay', 'ok', 'exactly', 'anyway'}
CONNECTORS = {'so', 'but', 'and', 'yet', 'because', 'although', 'however'}
CLAUSE_INTRODUCERS = {'once', 'when', 'whenever', 'while', 'until', 'unless',
                     'since', 'before', 'after', 'as', 'if', 'whether',
                     'because', 'although', 'though', 'even', 'provided'}
UNSAFE_END = {'a', 'an', 'the', 'to', 'of', 'for', 'with', 'from', 'by', 'at',
              'in', 'on', 'about', 'between', 'that', 'which', 'who', 'whose',
              'and', 'or', 'but', 'so', 'because', 'although', 'if', 'whether'}
UNSAFE_START = {'who', 'whose', 'which', 'that', 'where', 'of', 'to', 'with',
                'from', 'by', 'at', 'in', 'on', 'around', 'than', 'or'}


def clean(text):
    return re.sub(r'^[^\w]+|[^\w]+$', '', text.lower())


def split_long_utterance(segment, target, nlp):
    words = segment.get('words', [])
    duration = segment['end'] - segment['start']
    if duration <= target * 1.5 or len(words) < 4:
        return [segment.copy()]
    full_text = ' '.join(word['word'].strip() for word in words)
    doc = nlp(full_text)
    # A split must map to a whole Whisper word; spaCy tokens can subdivide a
    # contraction or URL. Never repeat or drop a word across spaCy spans.
    offsets = {}
    position = 0
    for index, word in enumerate(words):
        offsets[position] = index
        position += len(word['word'].strip()) + 1
    token_for_word = {index: token.i for token in doc if (index := offsets.get(token.idx)) is not None}
    candidates = {}

    def subject_before(verb, start):
        return any(child.dep_ in SUBJECT_DEPS and child.left_edge.i >= start for child in verb.children)

    def independent_start(token_idx):
        if token_idx >= len(doc):
            return False
        token = doc[token_idx]
        if clean(token.text) in UNSAFE_START:
            return False
        # A bounded lookahead recognizes subject+predicate or inverted questions,
        # not a comma-separated noun list or relative clause.
        for verb in doc[token_idx:min(len(doc), token_idx + 14)]:
            if verb.pos_ not in ('VERB', 'AUX') or verb.dep_ not in CLAUSE_DEPS:
                continue
            if not subject_before(verb, token_idx):
                continue
            if any(child.dep_ == 'mark' and clean(child.text) in {'that', 'if', 'whether'} for child in verb.children):
                continue
            subjects = [child for child in verb.children if child.dep_ in SUBJECT_DEPS]
            first = min([verb.i] + [s.left_edge.i for s in subjects]
                        + [c.i for c in verb.children if c.dep_ in {'aux', 'auxpass', 'neg'}])
            if first < token_idx:
                continue
            # The parser may label "once" as ADV rather than mark. If a clause
            # introducer precedes this subject, its subject is not a new turn.
            # Include the syntactic lead-in, not just subject+auxiliary tokens.
            leading = doc[max(0, first - 5):first]
            if any(t.head.i == verb.i and (t.dep_ == 'mark' or clean(t.text) in CLAUSE_INTRODUCERS)
                   and t.i < token_idx for t in leading):
                continue
            prefix = doc[token_idx:first]
            if all(t.pos_ in {'ADV', 'INTJ', 'CCONJ', 'SCONJ', 'PUNCT'} or clean(t.text) in TURN_MARKERS | CONNECTORS for t in prefix):
                return True
        return False

    def add(index, penalty, reason):
        if index <= 1 or index >= len(words) - 1:
            return
        left, right = clean(words[index - 1]['word']), clean(words[index]['word'])
        if left in UNSAFE_END | TURN_MARKERS | CLAUSE_INTRODUCERS or right in UNSAFE_START:
            return
        # Avoid splitting after a verb/auxiliary before its object, complement or
        # negation solely because a pause/metadata boundary exists.
        previous = doc[token_for_word[index - 1]] if index - 1 in token_for_word else None
        if previous is not None and previous.pos_ in {'AUX', 'ADP', 'DET', 'SCONJ', 'CCONJ', 'PART'}:
            return
        if previous is not None and previous.pos_ == 'VERB' and any(
                c.dep_ in {'dobj', 'obj', 'attr', 'acomp', 'xcomp'} and c.i >= token_for_word.get(index, len(doc)) for c in previous.children):
            return
        existing = candidates.get(index)
        if existing is None or penalty < existing[0]:
            candidates[index] = (penalty, reason)

    for index in range(1, len(words)):
        token_idx = token_for_word.get(index)
        if token_idx is None:
            continue
        gap = max(0, words[index]['start'] - words[index - 1]['end'])
        right = doc[token_idx]
        boundary_text = words[index - 1]['word'].strip()
        if independent_start(token_idx):
            # Accept sentence/coordinate/turn boundaries even if the recognizer
            # omits punctuation. Ordinary noun phrases do not pass this test.
            marker = clean(right.text) in TURN_MARKERS | CONNECTORS
            if right.is_sent_start or marker or boundary_text.endswith((',', ';', ':', '.', '?', '!')):
                add(index, 0.12 if marker or right.is_sent_start else 0.2, 'clause')
            else:
                add(index, 0.3, 'independent-clause')
        # A real pause plus grammatical phrase completion can support an inton-
        # ation group; a pause alone cannot cut "women / around the world".
        if gap >= 0.35:
            left_tokens = doc[:token_idx]
            if any(t.pos_ in ('VERB', 'AUX') for t in left_tokens) and right.pos_ not in {'ADP', 'DET', 'PART', 'PUNCT'}:
                # Permit a coordinated predicate (shared subject) after a pause,
                # but not a nominal list like "grammar and vocabulary".
                if clean(right.text) in {'and', 'but', 'yet'} and any(
                        t.pos_ == 'VERB' and t.dep_ == 'conj' for t in doc[token_idx:token_idx + 6]):
                    add(index, 0.35, 'pause-clause')
                elif independent_start(token_idx):
                    add(index, 0.08, 'pause-clause')

    if not candidates:
        return [segment.copy()]
    # Optimize over actual candidate boundaries. Oversized parts cost more, but
    # there is no fallback that cuts a phrase just to satisfy the target.
    points = [0] + sorted(candidates) + [len(words)]
    costs = [float('inf')] * len(points)
    next_point = [0] * len(points)
    costs[-1] = 0
    for a in range(len(points) - 2, -1, -1):
        for b in range(a + 1, len(points)):
            start, end = points[a], points[b]
            part_duration = words[end - 1]['end'] - words[start]['start']
            if part_duration <= 0:
                continue
            token_start = token_for_word.get(start, 0)
            token_end = token_for_word.get(end, len(doc))
            part_tokens = doc[token_start:token_end]
            # An earlier predicate elsewhere in the utterance cannot justify
            # "Well usually once" or a bare adverb/subject in this fragment.
            # Require a local predicate whose subject is contained in the part;
            # coordinated verbs may share a subject from the preceding clause.
            has_predicate = any(
                t.pos_ in {'VERB', 'AUX'} and t.dep_ in CLAUSE_DEPS
                and (any(c.dep_ in SUBJECT_DEPS and token_start <= c.left_edge.i < token_end
                         and c.i < token_end for c in t.children)
                     or t.dep_ == 'conj' and t.head.pos_ in {'VERB', 'AUX'})
                for t in part_tokens)
            if not has_predicate:
                continue
            # A local predicate alone is not enough: "we want to" and "the
            # children are" still depend on words after the proposed boundary.
            # Keep core arguments/complements and auxiliaries with their head.
            incomplete_dependency = any(
                (t.dep_ in SUBJECT_DEPS | {'aux', 'auxpass', 'neg'} and t.head.i >= token_end)
                or (t.pos_ in {'VERB', 'AUX'} and any(
                    c.dep_ in {'dobj', 'obj', 'attr', 'acomp', 'xcomp'} and c.i >= token_end
                    for c in t.children))
                for t in part_tokens)
            if incomplete_dependency:
                continue
            if end < len(words) and clean(words[end - 1]['word']) in CLAUSE_INTRODUCERS | UNSAFE_END | TURN_MARKERS:
                continue
            relative = part_duration / target
            score = (relative - 1) ** 2 + 4 * max(0, relative - 1.5) ** 2
            # Short fragments are legitimate only if structurally complete.
            # Discourage undersized clauses rather than forcing all candidates
            # selected by the parser to remain separate afterward.
            score += 3 * max(0, 0.5 - relative) ** 2
            score += (candidates[end][0] if end in candidates else 0) + costs[b]
            if score < costs[a]:
                costs[a], next_point[a] = score, b
    if not next_point[0]:
        return [segment.copy()]
    output = []
    cursor = 0
    while cursor < len(points) - 1:
        following = next_point[cursor]
        start, end = points[cursor], points[following]
        part_words = words[start:end]
        part = {'start': part_words[0]['start'], 'end': part_words[-1]['end'],
                'text': ' '.join(w['word'].strip() for w in part_words), 'words': part_words}
        if start:
            part['_keep_boundary'] = True
            part['boundary_reason'] = candidates[start][1]
        output.append(part)
        cursor = following
    if len(output) > 1:
        output[0]['_keep_boundary'] = True
    return output