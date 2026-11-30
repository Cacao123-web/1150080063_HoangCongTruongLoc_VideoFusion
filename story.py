"""Script-first narration backed by timestamped speech and sampled visual evidence."""
import json
import hashlib
import math
import os
import re
import unicodedata
import wave
import uuid
from pathlib import Path
from urllib.request import urlopen
from collections import Counter
from duration import matches_story_duration, matches_target, validate_target

from local_ai import (
    ROOT, TEXT_MODEL, VISION_MODEL, VOICE_MODELS, captions, check_ready, generate, matches_output_language,
    write_subtitles,
)

MODE = 'review_story'
LANGUAGES = ('vi', 'en')


def mark(progress, stage, completed, total):
    if hasattr(progress, 'parts'):
        progress.parts(stage, completed, total)
    else:
        progress(int(100 * completed / total), stage)


def cached(folder, kind, identity, compute, valid=lambda value: True):
    if folder is None:
        return compute()
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    path = folder / kind / (digest + '.json')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if valid(value):
            return value
    except (FileNotFoundError, ValueError):
        pass
    value = compute()
    if not valid(value):
        return value
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f'{uuid.uuid4().hex}.tmp'
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return value


def whisper_identity(model):
    from faster_whisper.utils import _MODELS
    from huggingface_hub import try_to_load_from_cache

    weights = Path(model) / 'model.bin'
    if not weights.is_file():
        repo = _MODELS.get(model, model)
        if '/' not in repo:
            return model
        resolved = try_to_load_from_cache(repo, 'model.bin')
        if not isinstance(resolved, str):
            return model
        weights = Path(resolved)
    return [model, str(weights.resolve()), weights.stat().st_size, weights.stat().st_mtime_ns]


def transcribe(path, wav, duration, progress, *, language=None, reuse=None, recovery_model=None):
    import numpy as np
    from faster_whisper import WhisperModel
    from pipeline import run

    model = WhisperModel(recovery_model or os.getenv('VF_WHISPER_MODEL', 'base'), device='cpu',
                         compute_type='int8', local_files_only=True,
                         cpu_threads=int(os.getenv('VF_CPU_THREADS', '4')))
    window_seconds = 25 if recovery_model else 15
    filters = ['-af', 'highpass=f=80,volume=6dB'] if recovery_model else []
    options = {'condition_on_previous_text': False, 'no_speech_threshold': .8} if recovery_model else {}

    def window(start):
        run(['ffmpeg', '-nostdin', '-y', '-v', 'error', '-ss', str(start), '-i', str(path),
             '-t', str(min(window_seconds, duration - start)), '-vn', *filters, '-ac', '1', '-ar', '16000',
             '-c:a', 'pcm_s16le', str(wav)])
        # Read PCM directly so Whisper does not need to decode through PyAV.
        with wave.open(str(wav)) as source:
            signal = np.frombuffer(source.readframes(source.getnframes()), dtype='<i2').astype(np.float32) / 32768
        if not signal.size:
            return [], None
        segments, info = model.transcribe(signal, beam_size=3, vad_filter=True,
                                          language=language, multilingual=language is None, **options)
        end = min(duration, start + window_seconds)
        spoken = [s for s in segments if s.text.strip() and 0 <= s.start < min(s.end, end - start)]
        detection = {'start': start, 'language': info.language,
                     'probability': info.language_probability} if spoken else None
        return [{'start': start + s.start,
                 'end': min(end, start + s.end),
                 'text': s.text.strip(),
                 'confidence': min(1., math.exp(s.avg_logprob) * (1 - s.no_speech_prob))}
                for s in spoken], detection

    transcript, detections = [], []
    failed_windows = 0
    total = math.ceil(duration / window_seconds)
    for index, start in enumerate(range(0, math.ceil(duration), window_seconds)):
        mark(progress, 'transcribe', index, total)
        try:
            segments, detection = reuse(index, lambda: window(start)) if reuse else window(start)
        except (OSError, RuntimeError, ValueError):
            failed_windows += 1
            continue
        transcript.extend(segments)
        if detection:
            detections.append(detection)
    wav.unlink(missing_ok=True)
    mark(progress, 'transcribe', total, total)
    detection = language_detection(transcript, detections)
    if failed_windows:
        detection['failed_windows'] = failed_windows
        story_event(progress, reason='speech_window_extraction_failed', failed_windows=failed_windows)
    return transcript, detection


def language_detection(transcript, detections):
    languages = sorted({d['language'] for d in detections})
    confident = {d['language'] for d in detections if d['probability'] >= .85}
    detected = languages[0] if len(languages) == 1 else None
    confirmed = detected in LANGUAGES and all(d['probability'] >= .85 for d in detections)
    return {'detected': languages, 'windows': detections, 'suggested': detected if confirmed else None,
            'reason': ('no_speech' if not transcript else 'mixed' if len(confident) > 1
                       else 'detected' if confirmed else 'uncertain')}


def ask(instruction, evidence, lang, properties, tokens, *, keep_alive=0, metrics=None):
    return generate(
        instruction + (' Write all prose in accented Vietnamese.' if lang == 'vi' else
                       ' Write all prose in English.') + '\nEVIDENCE JSON:\n' +
        json.dumps(evidence, ensure_ascii=False, separators=(',', ':')),
        lang=lang, json_output=True, tokens=tokens, keep_alive=keep_alive,
        timeout=max(180, tokens // 2) if 'items' in properties else 180, attempts=1,
        metrics=metrics,
        schema={'type': 'object', 'properties': properties, 'required': list(properties),
                'additionalProperties': False},
    )


TEXT = {'type': 'string'}
ITEMS = {'type': 'array', 'items': {
    'type': 'object', 'properties': {'text': TEXT, 'sources': {
        'type': 'array', 'items': {'type': 'integer'}, 'minItems': 1, 'maxItems': 3}},
    'required': ['text', 'sources'], 'additionalProperties': False}}


def validate_items(items, allowed):
    if not isinstance(items, list) or not items:
        raise ValueError('invalid_story_evidence')
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('invalid_story_evidence')
        refs = item.get('sources')
        if (not isinstance(refs, list) or not refs or
                any(type(ref) is not int or ref not in allowed for ref in refs) or
                not isinstance(item.get('text'), str) or not item['text'].strip()):
            raise ValueError('invalid_story_evidence')
        item['sources'] = sorted(set(refs))
        item['text'] = item['text'].strip()
    return items


def source_schema(structure, allowed):
    item = structure['items']['items']
    fields = item['properties']
    refs = fields['sources']
    sources = {**refs, 'items': {**refs['items'], 'enum': sorted(allowed)}}
    return {**structure, 'items': {**structure['items'], 'items': {
        **item, 'properties': {**fields, 'sources': sources}}}}


def story_event(progress, **fields):
    diagnostic = getattr(progress, 'story_diagnostic', None)
    if diagnostic:
        diagnostic(fields)


def visual_blocks(evidence):
    return [{**block, 'speech': '', 'speech_fragments': ''}
            for block in evidence if block.get('frame_times')]


def narration_supported(item, evidence, lang, progress):
    refs = set(item['sources'])
    cited = {'sources': item['sources'], 'narration': item['text'],
             'evidence': [block for block in evidence if refs.intersection(block['sources'])]}
    if not any(block['speech'] for block in cited['evidence']) and re.search(
            r'\b(?:nói|cho biết|chia sẻ|khẳng định)\s*(?::|rằng\b)|'
            r'\b(?:says?|states?|claims?)\s*(?::|that\b)', item['text'], re.IGNORECASE):
        return False
    uncertainty = r'không nhớ rõ|không chắc|không biết rõ|not sure|cannot remember'
    if not re.search(uncertainty + r'|có thể|ước chừng|possibly|approximately', item['text'], re.IGNORECASE):
        for token in re.findall(r'\b\d+[\w.-]*\b', item['text']):
            uncertain_token = rf'(?:{uncertainty})[^.!?]{{0,45}}\b{re.escape(token)}\b'
            if any(re.search(uncertain_token, block['speech'], re.IGNORECASE) for block in cited['evidence']):
                return False
    instruction = (
        'Judge whether every factual claim in narration is directly supported by its cited evidence. '
        'Set supported to true for faithful translations and conservative paraphrases of clear speech '
        'or visible actions. Set supported to false for added claims, contradictions, unrelated citations, '
        'or guessed names, numbers and conclusions. Weak speech alone is insufficient. '
        'For example, a person seated at a table supports someone sitting at a table, '
        'but it does not support someone waiting for a friend.'
    )
    if lang == 'vi':
        instruction += (' Trả về supported là true nếu mọi ý đều có căn cứ trực tiếp. '
                        'Bản dịch đúng nghĩa được chấp nhận. Nếu có ý mới hoặc suy đoán, trả về false.')
    # A single positive verdict for a long paragraph can hide an unsupported sentence.
    for sentence in subtitle_phrases(item['text']):
        response = synthesis(progress, instruction, [{**cited, 'narration': sentence}], lang,
                             {'supported': {'type': 'boolean'}}, 80,
                             keep_alive='90s', repairable=True)
        supported = response.get('supported')
        if type(supported) is not bool:
            raise ValueError('invalid_story_evidence')
        if not supported:
            return False
    return True


def repair_items(items, evidence, lang, progress, structure, word_budget, *, audit=False):
    allowed = {ref for block in evidence for ref in block['sources']}
    if not isinstance(items, list) or not items:
        raise ValueError('invalid_story_evidence')
    accepted = []
    for raw in items:
        item = raw
        for attempt in range(3):
            try:
                checked = validate_items([item.copy() if isinstance(item, dict) else item], allowed)
                if not third_person(checked[0]['text'], lang):
                    sentences = subtitle_phrases(checked[0]['text'])
                    safe = [sentence for sentence in sentences if third_person(sentence, lang)]
                    if not safe:
                        raise ValueError('story_narration_voice')
                    story_event(progress, rejected_sentences=len(sentences) - len(safe),
                                reason='story_narration_voice')
                    checked[0]['text'] = ' '.join(safe)
                    item = checked[0]
                if repeated_narration([*accepted, *checked]):
                    raise ValueError('repeated_narration')
                if audit and not narration_supported(checked[0], evidence, lang, progress):
                    raise ValueError('unsupported_narration')
                accepted.extend(checked)
                break
            except ValueError as exc:
                rejected = (len(subtitle_phrases(item['text'])) if isinstance(item, dict)
                            and isinstance(item.get('text'), str) else 1)
                story_event(progress, rejected_sentences=rejected, reason=str(exc))
                if attempt == 2:
                    error = ('story_narration_unsupported' if str(exc) == 'unsupported_narration'
                             else 'invalid_story_evidence')
                    raise ValueError(error) from exc
                prompt = (
                    'Write exactly one replacement voiceover paragraph in third person, using only evidence JSON. '
                    'Rewrite unsupported claims from the evidence. Cite the exact numeric sources for each claim. '
                    'Use intelligible speech or directly visible actions. Omit proper names, brands, '
                    'numbers, comparisons and explanations unless unequivocally supported. '
                    f'Use at most {max(1, round(word_budget / len(items)))} words. '
                    'Do not repeat these accepted paragraphs: ' +
                    json.dumps([p['text'] for p in accepted], ensure_ascii=False) +
                    '\nWrite a different, conservative claim if the previous claim cannot be verified. '
                    'Omit misrecognized words and never quote the transcript in first person.')
                if lang == 'vi':
                    prompt += ('\nViết câu trần thuật với chủ ngữ ngôi thứ ba, ví dụ “người giới thiệu” '
                               'khi phù hợp nguồn. Không dùng tôi, mình ở đầu câu, chúng ta hoặc các bạn.')
                if str(exc) == 'unsupported_narration':
                    prompt += '\nChoose a different observation directly stated or visible in the evidence.'
                cited = item.get('sources') if isinstance(item, dict) else None
                repair_evidence = [block for block in evidence
                                   if isinstance(cited, list) and any(ref in cited for ref in block['sources'])]
                if attempt or not repair_evidence:
                    used = {ref for entry in accepted for ref in entry['sources']}
                    available = [block for block in evidence if used.isdisjoint(block['sources'])]
                    # Keep the repair prompt focused and prefer clips that are unused by earlier paragraphs.
                    candidates = available or evidence
                    cited_candidates = [block for block in candidates if block in repair_evidence]
                    repair_evidence = (cited_candidates or candidates)[:2]
                    prompt += ('\nUse one clearly stated observation. Add a closely related detail only '
                               'if this evidence directly supports it.')
                repair_refs = {ref for block in repair_evidence for ref in block['sources']}
                repair_schema = source_schema({
                    'items': {**structure['items'], 'minItems': 1, 'maxItems': 1}}, repair_refs)
                replacement = synthesis(progress, prompt, repair_evidence, lang, repair_schema, 360,
                    keep_alive='90s', repairable=True)
                replacements = replacement.get('items')
                item = replacements[0] if isinstance(replacements, list) and len(replacements) == 1 else None
    return accepted


def draft_by_interval(raw_evidence, lang, progress, count, word_budget, *, conservative=False):
    items = []
    words = max(1, round(word_budget / count))

    def write_part(index, group):
        allowed = {ref for block in group for ref in block['sources']}
        structure = source_schema({'items': {**ITEMS, 'minItems': 1, 'maxItems': 1}}, allowed)
        instruction = (
            f'Write one paragraph for part {index + 1} of a {count}-part chronological voiceover. '
            f'Use about {max(1, round(words * .94))} words in two or three short sentences. '
            'Report only plainly intelligible speech or directly visible actions in these intervals. '
            'Use concrete third-person sentences. Convert speech into reported speech. '
            'Cite the numeric IDs of the intervals actually used. '
            'Omit uncertain proper names, numbers, product comparisons and reasons. '
            'Do not add an ending, recommendation or opinion unless it is clear in the evidence.'
        )
        if conservative:
            instruction += (' Describe the clearest supported observations first. Keep each sentence '
                            'independent and omit details that need interpretation or uncertain speech.')
        if lang == 'vi':
            instruction += (' Dùng chủ ngữ ngôi thứ ba phù hợp với nguồn, chẳng hạn “người giới thiệu”. '
                            'Không dùng tôi, mình ở đầu câu, chúng ta hoặc các bạn.')
        if not any(block['speech'] for block in group):
            instruction += (' Describe only actions and objects visible in the sampled frames. '
                            'Do not quote, attribute or infer any spoken words.')
        result = synthesis(progress, instruction, group, lang, structure, max(220, 4 * words),
                           keep_alive='90s', repairable=True)
        proposed = result.get('items')
        if not isinstance(proposed, list) or len(proposed) != 1:
            raise ValueError('invalid_story_evidence')
        return repair_items(proposed, group, lang, progress, structure, words, audit=True)

    for index in range(count):
        group = raw_evidence[index * len(raw_evidence) // count:(index + 1) * len(raw_evidence) // count]
        try:
            part = write_part(index, group)
        except ValueError as exc:
            visual = visual_blocks(group)
            if (str(exc) != 'story_narration_unsupported' or not visual
                    or not any(block['speech'] for block in group)):
                raise
            story_event(progress, reason='retry_with_visual_evidence', valid_evidence=len(visual))
            part = write_part(index, visual)
        items.extend(part)
    return {'items': items}


def collect_evidence(report, progress):
    chapters = report['ai']['chapters']
    chapter_by_id = {chapter['id']: chapter for chapter in chapters}
    if len(chapter_by_id) != len(chapters) or any(
            type(chapter['id']) is not int or not 0 <= chapter['start'] < chapter['end'] <= report.get('source_duration', math.inf)
            for chapter in chapters):
        raise ValueError('invalid_story_evidence')
    raw_evidence = []
    transcript = report['transcript']
    auto_fit = getattr(progress, 'fit_story', False)
    for chapter in chapters:
        speech = [s for s in transcript if s['start'] < chapter['end'] and
                  s['end'] > chapter['start']]
        fragments = ' '.join(s['text'] for s in speech if .15 <= s.get('confidence', 1.) < .45)
        clear = ' '.join(s['text'] for s in speech if s.get('confidence', 1.) >= .45)
        visual = chapter.get('visual_description', '').strip()
        frame_times = chapter.get('frame_times', [])
        if auto_fit and (not isinstance(frame_times, list) or len(frame_times) < 2
                         or any(type(t) not in (int, float) or not chapter['start'] <= t < chapter['end']
                                for t in frame_times) or len(set(frame_times)) < 2):
            visual = ''
        if not auto_fit and transcript and not (clear.strip() or fragments.strip()):
            continue
        if not (clear.strip() or visual or (not auto_fit and fragments.strip())):
            continue
        block = {'sources': [chapter['id']], 'start': chapter['start'], 'end': chapter['end'],
                 'speech': clear, 'sampled_frames': visual}
        if visual and frame_times:
            block['frame_times'] = frame_times
        if fragments:
            block['speech_fragments'] = fragments
        raw_evidence.append(block)

    supported = {ref for block in raw_evidence for ref in block['sources']}
    story_event(progress, transcript_segments=len(transcript),
                image_descriptions=sum(bool(c.get('visual_description', '').strip()) for c in chapters),
                valid_evidence=len(supported))
    if not supported:
        raise ValueError('story_insufficient_evidence')
    return raw_evidence


def draft(report, lang, progress, *, budget=None, measured=None, correction=None):
    raw_evidence = collect_evidence(report, progress)
    chapters = report['ai']['chapters']
    chapter_by_id = {chapter['id']: chapter for chapter in chapters}
    supported = {block['sources'][0] for block in raw_evidence}
    auto_fit = getattr(progress, 'fit_story', False)
    report['warnings'] = []
    report['completion'] = 'full'
    target = report['target_seconds']
    evidence = raw_evidence
    evidence_limit = 9000 if auto_fit else 3600
    if len(json.dumps(raw_evidence, ensure_ascii=False, separators=(',', ':'))) >= evidence_limit:
        evidence = condense(chapters, raw_evidence, lang, progress, max_notes=max(8, math.ceil(target / 24)))
    else:
        for block in raw_evidence:
            chapter_by_id[block['sources'][0]]['summary'] = (
                block['speech'] or block.get('speech_fragments') or block['sampled_frames'])

    progress(0, 'script')
    words_per_second = 4.2 if lang == 'vi' else 2.8
    word_budget = budget if budget is not None else max(1, round(target * words_per_second / .94))
    paragraph_limit = max(2, math.ceil(target / 12))
    intro = ('Return the narration items only. Begin with the clearest supported topic or visible action. ' if auto_fit else
             'Also return a one-sentence overview of the stated topic, development and takeaway. ')
    instruction = intro + (
        'Use evidence from across the entire video. The items form one coherent third-person voiceover, in narrative '
        'order, with no headings, timestamps or production directions in the spoken text. '
        'For lessons, news and tutorials, explain the actual subject in its natural structure. '
        'Tell what happened, without describing the camera or addressing the viewer. '
        'Prefer clear speech for the spoken topic. For intervals without clear speech, use only directly '
        'visible actions and objects. Preserve whether the speaker praises, criticizes or is undecided. '
        'Weak speech fragments are context only. Omit unclear product names, comparisons, numbers and '
        'causes. Every sentence must be supported by the original chapters it cites. '
        'For a product review, narrate the evaluation and its supported observations. Street scenery, '
        'clothing and filming activity do not establish the topic of the spoken review. '
        'Use short sentences with one concrete observation each. '
        'If a name or object in the transcript sounds wrong and the images do not corroborate it, '
        'use a generic description supported by both, or omit it. '
        'Never guess names, emotions, causes, or the ending. Say when essential information is unclear. '
        f'The exact requested duration is {target} seconds at natural speaking speed. '
        f'Target about {max(1, round(word_budget * .94))} space-separated words, with a maximum of {word_budget}. '
        'Keep the ending. Add only distinct supported details when more length is needed. '
        'Do not repeat ideas, use filler or invent events to meet the duration. '
        f'Provide at most {paragraph_limit} paragraphs, each citing original source IDs. '
        'Spread the narration across the source. Cite different intervals when paragraphs cover different events.')
    minimum_paragraphs = 1
    if measured is not None:
        direction = 'Expand' if measured < target else 'Condense'
        previous = [item['text'] for item in report['draft_story']]
        previous_words = sum(len(text.split()) for text in previous)
        instruction += (
            f' {direction} the previous {previous_words}-word draft, which measured {measured:.2f} seconds. '
            'Keep its supported storyline and ending, and check every detail against the evidence. '
            'Use the previous draft only as text to revise.\nPREVIOUS DRAFT:\n'
            + json.dumps(previous, ensure_ascii=False))
        if measured < target:
            minimum_paragraphs = min(paragraph_limit, len(supported))
            words_per_paragraph = max(1, round(word_budget * .94 / minimum_paragraphs))
            instruction += (
                f' Write {minimum_paragraphs} complete paragraphs of about {words_per_paragraph} '
                'space-separated words each. Each paragraph should cover a different supported detail. '
                'The word target applies to the narration alone, excluding the overview. '
                'Cite enough source intervals to cover each paragraph.')
    if correction == 'empty_narration':
        instruction += ' Use complete speakable sentences and ordinary punctuation.'
    if correction == 'story_scene_too_short':
        instruction += (' Give each paragraph enough distinct chronological source intervals '
                        'to cover its spoken length. Split paragraphs that cite too little footage.')
    if lang == 'vi':
        instruction += (
            '\nViết ngắn gọn bằng tiếng Việt có dấu. Tổng quan nêu chủ đề, diễn biến chính và kết quả '
            'thể hiện trong nguồn. Lời kể dùng ngôi thứ ba và đi theo trình tự sự việc. Giữ đúng ai làm gì. '
            'Không dùng đại từ tôi, mình ở đầu câu, chúng ta hoặc các bạn. Không dùng tên nhận dạng mơ hồ. '
            'Nếu lời nhận dạng có từ nghe sai hoặc hình ảnh mâu thuẫn, chỉ dùng cách gọi chung có căn cứ. '
            'Không sao chép lời xưng tôi hoặc ghép các câu mô tả khung hình.')
    structure = {'items': {**ITEMS, 'minItems': minimum_paragraphs, 'maxItems': paragraph_limit}}
    if not auto_fit:
        structure['overview'] = TEXT
    allowed = {ref for fact in evidence for ref in fact['sources']}
    structure = source_schema(structure, allowed)
    instruction += (' The sources arrays in EVIDENCE JSON contain chapter IDs, never timestamps or '
                    'paragraph numbers. Use the exact values shown. Cite multiple relevant chapters '
                    'when a paragraph discusses several observations.')
    token_budget = max(280, 3 * word_budget + 130) if auto_fit else max(1050, 4 * word_budget + 300)
    visual_evidence = visual_blocks(raw_evidence) if auto_fit else []
    visual_coverage = sum(block['end'] - block['start'] for block in visual_evidence)
    validation_error = 'story_draft_too_long'
    candidate = None
    for attempt in range(3):
        use_visual = (attempt > 0 and validation_error == 'story_narration_unsupported'
                      and len(visual_evidence) >= minimum_paragraphs and visual_coverage >= target)
        by_interval = (auto_fit and target <= 60 and len(raw_evidence) > 1
                       and (use_visual or attempt == 2
                            or (attempt == 0 and len(raw_evidence) >= 2 * paragraph_limit)))
        try:
            if by_interval:
                interval_evidence = visual_evidence if use_visual else raw_evidence
                if use_visual:
                    story_event(progress, reason='retry_with_visual_evidence', valid_evidence=len(visual_evidence))
                result = draft_by_interval(interval_evidence, lang, progress,
                                           min(paragraph_limit, len(interval_evidence)), word_budget,
                                           conservative=attempt == 2)
            else:
                result = synthesis(progress, instruction, evidence, lang, structure,
                                   token_budget, repairable=True)
        except ValueError as exc:
            validation_error = str(exc)
            if validation_error not in ('invalid_story_evidence', 'story_narration_unsupported'):
                raise
            story_event(progress, reason=validation_error)
            if attempt == 2:
                raise
            instruction += (' Return grounded third-person items. Every item must contain text and a '
                            'nonempty sources array using only numeric IDs present in the evidence.')
            continue
        except RuntimeError as exc:
            if 'exceeded token limit' not in str(exc):
                raise
            if attempt == 2:
                raise ValueError('story_draft_too_long') from exc
            instruction += '\nReturn compact JSON. Use one or two concise sentences per paragraph.'
            continue
        try:
            proposed = result.get('items')
            if not isinstance(proposed, list) or not minimum_paragraphs <= len(proposed) <= paragraph_limit:
                story_event(progress, rejected_sentences=len(proposed) if isinstance(proposed, list) else 0,
                            reason='invalid_paragraph_count')
                raise ValueError('invalid_story_evidence')
            if by_interval:
                items = validate_items(proposed, supported)
                if repeated_narration(items):
                    raise ValueError('invalid_story_evidence')
            else:
                items = repair_items(proposed, raw_evidence, lang, progress,
                                     source_schema(structure, supported), word_budget, audit=auto_fit)
        except ValueError as exc:
            validation_error = str(exc)
            if attempt == 2:
                raise
            instruction += ('\nStart again from the supplied evidence. Use one clearly grounded observation '
                            'per sentence. Omit uncertain product names, rankings and causal claims.')
            continue
        overview = result.get('overview') if not auto_fit else ' '.join(
            re.split(r'(?<=[.!?…])\s+', item['text'], maxsplit=1)[0]
            for item in (items if len(items) == 1 else (items[0], items[-1])))
        if not isinstance(overview, str):
            raise ValueError('invalid_story_evidence')
        narration = ' '.join(item['text'] for item in items)
        candidate = (overview, items)
        if not all(matches_output_language(text, lang) for text in (overview, *(item['text'] for item in items))):
            validation_error = 'ai_output_language'
            instruction += ' Rewrite every paragraph entirely in the requested language using the Latin alphabet.'
        elif not third_person(narration, lang):
            validation_error = 'story_narration_voice'
        elif not auto_fit and len(narration.split()) > word_budget:
            validation_error = 'story_draft_too_long'
            instruction += f' Shorten the narration to at most {word_budget} words.'
            continue
        else:
            break
        instruction += (' Use only third person throughout. Never copy first-person speech. '
                        'Viết bằng ngôi thứ ba. Không dùng đại từ tôi, chúng tôi, chúng ta.' if lang == 'vi' else
                        ' Use only third person throughout. Never use I, we, or you, including copied speech.')
    else:
        if candidate:
            overview, items = candidate
            report['ai'].update(overview=overview, language=lang)
            report.update(draft_story=items, draft_validation_error=validation_error)
        raise ValueError(validation_error)
    report.pop('draft_validation_error', None)
    if auto_fit:
        progress.narration_evidence = raw_evidence
    report['ai'].update(overview=overview, language=lang)
    report.update(text_summary=overview, draft_story=items,
                  draft_scripts=[item['text'] for item in items])


def synthesis(progress, instruction, evidence, lang, properties, tokens, *, keep_alive=0, repairable=False):
    folder = getattr(progress, 'cache_dir', None)
    identity = getattr(progress, 'text_identity', None)
    def validate(result):
        if not isinstance(result, dict):
            raise ValueError('invalid_story_evidence')
        if 'items' in properties and not repairable:
            validate_items(result.get('items'), {ref for block in evidence for ref in block['sources']})
        for key in ('summary', 'overview'):
            if key in properties and (not isinstance(result.get(key), str) or not result[key].strip()):
                raise ValueError('invalid_story_evidence')
        return result

    def valid_cached(result):
        try:
            validate(result)
        except ValueError:
            return False
        return True

    def compute():
        options = {'keep_alive': keep_alive} if keep_alive else {}
        if hasattr(progress, 'metrics'):
            options['metrics'] = progress.metrics
        try:
            result = ask(instruction, evidence, lang, properties, tokens, **options)
        except RuntimeError as exc:
            if repairable and str(exc) in ('AI returned an empty response.',
                                           'AI returned invalid JSON. Create a new run to retry.'):
                raise ValueError('invalid_story_evidence') from exc
            raise
        return validate(result)

    return cached(folder if identity and not repairable else None, 'qwen',
                  [identity, 'story-batch-v3', instruction, evidence, lang, properties, tokens],
                  compute, valid_cached)


def evidence_batches(blocks):
    group = []
    size = 0
    for block in blocks:
        length = len(json.dumps(block, ensure_ascii=False))
        if group and (len(group) == 4 or size + length > 2800):
            yield group
            group, size = [], 0
        group.append(block)
        size += length
    if group:
        yield group


def condense(chapters, raw_evidence, lang, progress, *, max_notes=8):
    chapter_by_id = {chapter['id']: chapter for chapter in chapters}
    facts = []
    batches = list(evidence_batches(raw_evidence))
    for index, group in enumerate(batches):
        mark(progress, 'ai_summary', index, len(batches))
        refs = [block['sources'][0] for block in group]
        request = ('In at most 75 words, summarize the main topic, people, events or claims, '
                   'and any outcome across all these consecutive intervals. Keep their order. Use third person. '
                   'Speech fragments are imperfect. Use recurring intelligible phrases to infer broad topics, '
                   'and ignore unclear names and numbers. For intervals without clear speech, summarize only directly visible actions. '
                   'Preserve who did what to whom and distinguish praise, criticism and uncertainty. '
                   'Retain brief supporting spoken phrases. Omit unclear speech instead of reconstructing it.')
        try:
            note = synthesis(progress, request, group, lang, {'summary': TEXT}, 320, keep_alive='90s')['summary']
        except RuntimeError as exc:
            if 'exceeded token limit' not in str(exc):
                raise
            note = synthesis(progress, request + ' Return two concise sentences.', group, lang,
                             {'summary': TEXT}, 360, keep_alive='90s')['summary']
        for ref, block in zip(refs, group):
            chapter_by_id[ref]['summary'] = (
                block['speech'] or block.get('speech_fragments') or block['sampled_frames'])
        if not matches_output_language(note, lang):
            note = ' '.join(block['speech'] or block.get('speech_fragments') or block['sampled_frames']
                            for block in group)
        facts.append({'text': note, 'sources': refs})
    mark(progress, 'ai_summary', len(batches), len(batches))

    while len(facts) > max_notes:
        condensed = []
        groups = list(evidence_batches(facts))
        if all(len(group) <= 2 for group in groups):
            groups = [facts[i:i + 3] for i in range(0, len(facts), 3)]
        stage = 'ai_merge'
        for index, group in enumerate(groups):
            mark(progress, stage, index, len(groups))
            if len(group) <= 2:
                condensed.extend(group)
                continue
            allowed = {ref for item in group for ref in item['sources']}
            schema = source_schema({'items': {**ITEMS, 'maxItems': 2}}, allowed)
            result = synthesis(
                progress,
                'Combine adjacent notes into at most two chronological evidence entries of at most '
                '55 words each. Keep the main topic, important developments and any stated ending. '
                'Each entry must cite the original sources supporting it. Preserve uncertainty.',
                group, lang, schema, 450, keep_alive='90s')
            items = validate_items(result['items'], allowed)
            if len(items) > 2:
                raise ValueError('invalid_story_evidence')
            condensed.extend(items)
        mark(progress, stage, len(groups), len(groups))
        facts = condensed
    return facts


def third_person(text, lang):
    pattern = (r'\b(?:tôi|chúng ta|chúng mình)\b|\bcác bạn\b(?!\s+nhỏ\b)'
               r'|\bcác bạn nhỏ\s*(?:,|hãy\b)'
               r'|(?:^|(?<=[.!?])\s+)(?:mình|tụi mình|I)\b'
               if lang == 'vi' else r'\b(?:I|we|my|our|you|your)\b')
    return re.search(pattern, text, flags=re.IGNORECASE) is None


def approved_story(report, scripts, source_fields):
    draft_story = report['draft_story']
    if len(scripts) != len(draft_story) or len(source_fields) != len(draft_story):
        raise ValueError('invalid_story_evidence')
    allowed = {chapter['id'] for chapter in report['ai']['chapters']}
    items = []
    for original, text, field in zip(draft_story, scripts, source_fields):
        if not field and text != original['text']:
            raise ValueError('invalid_story_evidence')
        refs = [int(ref.strip()) for ref in field.split(',')] if field else original['sources']
        if len(refs) > 8:
            raise ValueError('invalid_story_evidence')
        items.append({'text': text, 'sources': refs})
    narration = ' '.join(scripts)
    lang = report['ai']['language']
    if not matches_output_language(narration, lang):
        raise ValueError('ai_output_language')
    if not third_person(narration, lang):
        raise ValueError('story_narration_voice')
    return validate_items(items, allowed)


def repeated_narration(items):
    sentences = []
    for item in items:
        text = unicodedata.normalize('NFKC', item['text']).casefold()
        for sentence in re.split(r'[.!?…]+', text):
            words = re.findall(r'\w+', sentence)
            if words:
                sentences.append(tuple(words))
    return len(sentences) != len(set(sentences))


def automatic_approval(report):
    if not report['ai'].get('language'):
        raise ValueError('story_language_uncertain')
    items = report.get('draft_story')
    if not items:
        raise ValueError('story_insufficient_evidence')
    overview = report['ai'].get('overview', '').strip()
    if not overview or len(overview) > 2000 or not matches_output_language(overview, report['ai']['language']):
        raise ValueError('ai_output_language')
    scripts = [item['text'] for item in items]
    if any(not text.strip() or len(text) > 4000 for text in scripts):
        raise ValueError('story_draft_too_long')
    if not all(matches_output_language(text, report['ai']['language']) for text in scripts):
        raise ValueError('ai_output_language')
    approved = approved_story(report, scripts, [''] * len(items))
    if repeated_narration(approved):
        raise ValueError('invalid_story_evidence')
    return {'approved': approved, 'overview': overview}


def edited_story(report, edits):
    overview = edits['overview'].strip()
    language = report['ai']['language']
    scripts = [text.strip() for text in edits['scripts']]
    if not overview or len(overview) > 2000 or not matches_output_language(overview, language):
        raise ValueError('ai_output_language')
    if any(not text or len(text) > 4000 for text in scripts):
        raise ValueError('story_draft_too_long')
    if not all(matches_output_language(text, language) for text in scripts):
        raise ValueError('ai_output_language')
    approved = approved_story(report, scripts, edits['sources'])
    for item, ranges in zip(approved, edits['ranges'], strict=True):
        if any(not 0 <= start < end <= report['source_duration'] for start, end in ranges):
            raise ValueError('invalid_story_evidence')
        if ranges:
            item['ranges'] = ranges
    return {'approved': approved, 'overview': overview, 'subtitles': edits['subtitles']}


def process(path, outdir, target, progress, action):
    import time
    from pipeline import probe, runtime_versions, finish_result
    import gemini_ai

    if action:
        existing = json.loads((outdir / 'analysis.json').read_text(encoding='utf-8'))
        use_gemini = existing.get('ai', {}).get('provider') == 'gemini'
    else:
        use_gemini = gemini_ai.provider() == 'gemini'
    if use_gemini and not (action and 'approved' in action):
        return gemini_ai.process(path, outdir, target, progress, action)

    started = time.perf_counter()
    outdir.mkdir(parents=True, exist_ok=True)
    checkpoint = outdir / 'analysis.json'
    cache_dir = getattr(progress, 'cache_dir', None)
    source_hash = None
    versions = runtime_versions()
    model_threads = os.getenv('VF_CPU_THREADS', '4')

    def source_cache(kind, settings, compute, valid=lambda value: True):
        nonlocal source_hash
        if cache_dir is not None and source_hash is None:
            with Path(path).open('rb') as source:
                source_hash = hashlib.file_digest(source, 'sha256').hexdigest()
        return cached(cache_dir, kind, [source_hash, settings], compute, valid)

    def speech(duration, language=None, recovery_model=None):
        model = recovery_model or os.getenv('VF_WHISPER_MODEL', 'base')
        method = 'pcm-25-recovery-v1' if recovery_model else 'pcm-15-v2'
        settings = [method, duration, language, versions, model_threads,
                    whisper_identity(model) if cache_dir is not None else model]
        def valid_segments(segments):
            return isinstance(segments, list) and all(
                isinstance(s, dict) and isinstance(s.get('text'), str) and s['text'].strip()
                and all(type(s.get(key)) in (int, float) for key in ('start', 'end', 'confidence'))
                and 0 <= s['start'] < s['end'] <= duration and 0 <= s['confidence'] <= 1
                for s in segments)

        def valid_window(pair):
            return (isinstance(pair, (list, tuple)) and len(pair) == 2
                    and valid_segments(pair[0]) and bool(pair[0])
                    and isinstance(pair[1], dict)
                    and type(pair[1].get('start')) in (int, float)
                    and isinstance(pair[1].get('language'), str)
                    and type(pair[1].get('probability')) in (int, float)
                    and 0 <= pair[1]['probability'] <= 1)

        def valid_speech(pair):
            return (isinstance(pair, (list, tuple)) and len(pair) == 2
                    and valid_segments(pair[0]) and bool(pair[0])
                    and isinstance(pair[1], dict) and 'suggested' in pair[1]
                    and pair[1]['suggested'] in (None, *LANGUAGES)
                    and not pair[1].get('failed_windows'))

        def compute():
            args = (path, outdir / 'story_audio.wav', duration, progress)
            options = {'language': language} if language else {}
            if recovery_model:
                options['recovery_model'] = recovery_model
            if cache_dir is not None:
                options['reuse'] = lambda index, fn: source_cache('speech-parts', [settings, index], fn, valid_window)
            return transcribe(*args, **options)
        return source_cache('speech', settings, compute, valid_speech)

    def save_checkpoint():
        temporary = checkpoint.with_suffix('.tmp')
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(checkpoint)

    if action:
        report = json.loads(checkpoint.read_text(encoding='utf-8'))
        report['target_seconds'] = report['requested_target_seconds'] = validate_target(
            target, report.get('source_video_duration', report['source_duration']))
        if 'approved' in action:
            report.pop('draft_validation_error', None)
            report['approved_story'] = action['approved']
            report['subtitle_options'] = action.get('subtitles', {})
            overview = action.get('overview', report['ai']['overview'])
            report['ai']['overview'] = overview
            report['text_summary'] = overview
            return finish_result(path, outdir, report, progress)
        lang = action.get('language') or report['ai'].get('language')
        source_language = action.get('source_language')
        if (source_language and report.get('source_has_audio') and
                report.get('transcript_language') != source_language):
            report['transcript'], _ = speech(report['source_duration'], source_language)
            report['transcript_language'] = source_language
    else:
        progress(0, 'read')
        meta = probe(path)
        video_duration = meta.get('video_duration', meta['duration'])
        target = validate_target(target, video_duration)
        duration = video_duration if meta['duration'] - video_duration > .1 else meta['duration']
        check_ready()
        transcript, detection = [], language_detection([], [])
        if meta['audio']:
            try:
                transcript, detection = speech(duration)
            except (OSError, RuntimeError, ValueError):
                story_event(progress, reason='speech_extraction_failed')
        lang = detection['suggested']
        speech_model = os.getenv('VF_WHISPER_MODEL', 'base') if meta['audio'] else None
        if (getattr(progress, 'fit_story', False) and meta['audio'] and
                not any(s.get('confidence', 1.) >= .45 for s in transcript)):
            recovery_model = os.getenv('VF_WHISPER_RECOVERY_MODEL', 'small')
            if isinstance(whisper_identity(recovery_model), list):
                try:
                    recovered, recovered_detection = speech(duration, lang, recovery_model)
                except (OSError, RuntimeError, ValueError):
                    story_event(progress, reason='speech_recovery_failed')
                else:
                    if any(s['confidence'] >= .45 for s in recovered):
                        transcript, detection = recovered, recovered_detection
                        lang = lang or detection.get('suggested')
                        speech_model = recovery_model
        report = {'algorithm': 'script-first-v1', 'mode': MODE, 'source_duration': duration,
                  'source_has_audio': meta['audio'], 'source_video_duration': video_duration,
                  'requested_target_seconds': target, 'target_seconds': target,
                  'transcript': transcript, 'transcript_language': lang, 'language_detection': detection,
                  'whisper_model': speech_model,
                  'ai': {'chapters': [], 'vision_model': VISION_MODEL,
                         'text_model': os.getenv('VF_TEXT_MODEL', TEXT_MODEL),
                         'sampling': 'Three frames per interval across the source; '
                                                     '15-second intervals up to 120 intervals.'},
                  'warnings': [], 'selected': [], 'segments': [], 'metrics': None,
                  'runtime': versions, 'completion': 'full'}
    report['low_confidence_speech'] = sum(s.get('confidence', 1.) < .45 for s in report['transcript'])
    prior_elapsed = report.get('analysis_elapsed', 0)
    if not action:
        report['analysis_elapsed'] = time.perf_counter() - started
        save_checkpoint()
    lang = getattr(progress, 'output_language', None) or lang
    if getattr(progress, 'fit_story', False) and not lang:
        lang = 'vi'
    if lang:
        if not report['ai']['chapters']:
            progress(0, 'ai_vision')
            weights = sorted((file.name, file.stat().st_size, file.stat().st_mtime_ns)
                             for file in (ROOT / 'models' / 'smolvlm2').iterdir()
                             if file.is_file()) if cache_dir is not None else []
            duration = report['source_duration']
            settings = ['timestamped-frames-v2', duration, VISION_MODEL, weights, versions, model_threads]
            count = min(120, math.ceil(duration / 15))
            width = duration / count

            def valid_chapter(chapter, index):
                if not isinstance(chapter, dict):
                    return False
                start, end = chapter.get('start'), chapter.get('end')
                times = chapter.get('frame_times')
                return (type(chapter.get('id')) is int and chapter['id'] == index
                        and type(start) in (int, float) and type(end) in (int, float)
                        and 0 <= start < end <= duration
                        and math.isclose(start, index * width)
                        and math.isclose(end, min(duration, (index + 1) * width))
                        and isinstance(chapter.get('visual_description'), str)
                        and bool(chapter['visual_description'].strip())
                        and isinstance(times, list) and len(times) >= 2
                        and all(type(t) in (int, float) and start <= t < end for t in times)
                        and times == sorted(set(times)))

            def valid_chapters(rows):
                return (isinstance(rows, list) and len(rows) == count
                        and all(valid_chapter(row, index) for index, row in enumerate(rows)))

            def visual():
                options = {'story': True}
                if cache_dir is not None:
                    options['reuse'] = lambda index, fn: source_cache('vision-parts', [settings, index], fn,
                                                                 lambda row: valid_chapter(row, index))
                return captions(path, duration, progress, **options)
            report['ai']['chapters'] = source_cache('vision', settings, visual, valid_chapters)
        if not report.get('draft_story'):
            report['analysis_elapsed'] = prior_elapsed + time.perf_counter() - started
            save_checkpoint()
        if getattr(progress, 'fit_story', False) and not action:
            for chapter in report['ai']['chapters']:
                chapter['end'] = min(chapter['end'], report['source_video_duration'])
            from story_timing import plan_story, NARRATION_FAILURES
            try:
                plan_story(outdir, report, lang, progress)
            except (ValueError, RuntimeError) as exc:
                if str(exc) not in NARRATION_FAILURES:
                    raise
                from pipeline import process as media_process
                story_event(progress, requested_seconds=target, result='source_fallback', reason=str(exc))
                return media_process(path, outdir, 'visual', target, progress,
                                     fallback_reason=str(exc))
            report['analysis_elapsed'] = time.perf_counter() - started
            save_checkpoint()
            return None, report
        if cache_dir is not None:
            model = os.getenv('VF_TEXT_MODEL', TEXT_MODEL)
            with urlopen('http://127.0.0.1:11434/api/tags', timeout=5) as response:
                progress.text_identity = next((m['digest'] for m in json.load(response)['models']
                                               if m['name'] == model), None)
        try:
            if not (action and action.get('resume_draft') and report.get('draft_story')):
                draft(report, lang, progress)
            if getattr(progress, 'fit_story', False):
                edits = action.get('saved_edits') if action else None
                edited = edited_story(report, edits) if edits else None
                for attempt in range(4):
                    items = edited['approved'] if edited else report['draft_story']
                    natural_duration = None
                    try:
                        cues, frames, natural_duration = fit_narration(
                            outdir, items, lang, report['target_seconds'], progress)
                        measured = sum(frames) / 25
                        progress(0, 'validate_story')
                        approval = edited or automatic_approval(report)
                        scene_plan(report, approval['approved'], frames)
                        if not matches_target(measured, report['target_seconds']):
                            raise ValueError('target_duration_unmet')
                    except ValueError as exc:
                        story_event(progress, reason=str(exc))
                        if edits or attempt == 3:
                            raise
                        if str(exc) == 'target_duration_unmet' and measured > report['target_seconds']:
                            trimmed = trim_narration(items, cues, measured, report['target_seconds'])
                            evidence = getattr(progress, 'narration_evidence', None)
                            if trimmed and evidence and all(
                                    narration_supported(item, evidence, lang, progress)
                                    for original, item in zip(items, trimmed) if original != item):
                                endpoints = trimmed if len(trimmed) == 1 else (trimmed[0], trimmed[-1])
                                overview = ' '.join(subtitle_phrases(item['text'])[0] for item in endpoints)
                                report['ai']['overview'] = report['text_summary'] = overview
                                report.update(draft_story=trimmed, draft_scripts=[item['text'] for item in trimmed])
                                continue
                        words = sum(len(item['text'].split()) for item in items)
                        budget = (max(1, round(words * report['target_seconds'] / natural_duration / .94))
                                  if natural_duration else None)
                        draft(report, lang, progress, budget=budget, measured=natural_duration,
                              correction=str(exc))
                    else:
                        progress.story_audio = (cues, frames)
                        progress.story_approval = approval
                        break
        except ValueError:
            if report.get('draft_story'):
                report['analysis_elapsed'] = prior_elapsed + time.perf_counter() - started
                save_checkpoint()
            raise
    report['analysis_elapsed'] = prior_elapsed + time.perf_counter() - started
    save_checkpoint()
    return None, report


def subtitle_phrases(text):
    return re.split(r'(?<=[.!?…])\s+', ' '.join(text.split()))


def trim_narration(items, cues, measured, target):
    phrases = [subtitle_phrases(item['text']) for item in items]
    if sum(map(len, phrases)) != len(cues):
        return None
    candidates = []
    offset = 0
    for index, sentences in enumerate(phrases):
        # Keep each paragraph's opening sentence and the final sentence of the story.
        limit = len(sentences) - (index == len(phrases) - 1)
        for position in range(1, limit):
            cue = cues[offset + position]
            candidates.append((cue['end'] - cue['start'], index, position))
        offset += len(sentences)
    removed = set()
    while measured > target * 1.05 and candidates:
        viable = [option for option in candidates if measured - option[0] >= target * .9]
        if not viable:
            break
        choice = min(viable, key=lambda option: abs(measured - option[0] - target))
        length, index, position = choice
        measured -= length
        removed.add((index, position))
        candidates.remove(choice)
    if not removed or not matches_target(measured, target):
        return None
    return [{**item, 'text': ' '.join(sentence for position, sentence in enumerate(sentences)
                                      if (index, position) not in removed)}
            for index, (item, sentences) in enumerate(zip(items, phrases, strict=True))]


def scene_start(start, capacity, frames, narration, transcript, frame_times=()):
    """Within the cited range, prefer speech moments that share content with the narration."""
    end = start + capacity / 25
    duration = frames / 25
    terms = set(re.findall(r'[^\W\d_]{3,}', narration.casefold()))
    anchors = []
    for segment in transcript:
        center = (segment['start'] + segment['end']) / 2
        if start <= center < end and segment.get('confidence', 1.) >= .45:
            shared = terms.intersection(re.findall(r'[^\W\d_]{3,}', segment['text'].casefold()))
            if shared:
                anchors.append((center, sum(len(word) for word in shared)))
    if not anchors:
        anchors = [(at, 1) for at in frame_times if start <= at < end]
    if not anchors:
        return start + (capacity - frames) / 50
    options = [start, end - duration]
    options.extend(max(start, min(end - duration, center - duration / 2)) for center, _ in anchors)
    return max(options, key=lambda left: sum(
        weight for at, weight in anchors if left <= at <= left + duration))


def narration_audio(outdir, items, voice_name, target, progress, pace=1.):
    from importlib.metadata import version
    from piper import PiperVoice
    from piper.config import SynthesisConfig

    model = ROOT / 'models' / 'voices' / (voice_name + '.onnx')
    fingerprint = [version('piper-tts'), voice_name, [(file.stat().st_size, file.stat().st_mtime_ns)
                    for file in (model, model.with_suffix('.onnx.json'))],
                   [item['text'] for item in items]]
    if pace != 1.:
        fingerprint.append(pace)
    key = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False).encode()).hexdigest()
    metadata = outdir / 'narration.json'
    wav = outdir / 'narration.wav'
    if metadata.is_file() and wav.is_file():
        try:
            stored = json.loads(metadata.read_text(encoding='utf-8'))
            frames = stored['frames']
            cues = stored['cues']
            if (stored['key'] == key and len(frames) == len(items)
                    and all(type(n) is int and n > 0 for n in frames)
                    and sum(frames) / 25 <= target
                    and len(cues) == sum(len(subtitle_phrases(item['text'])) for item in items)):
                with wave.open(str(wav)) as audio:
                    expected = round(sum(frames) * audio.getframerate() / 25)
                    if (audio.getnchannels() == 1 and audio.getsampwidth() == 2
                            and audio.getnframes() == expected and wav.stat().st_size >= expected * 2 + 44):
                        return cues, frames
        except (OSError, ValueError, TypeError, KeyError, EOFError, wave.Error):
            pass
    voice = PiperVoice.load(str(model))
    rate = voice.config.sample_rate
    config = SynthesisConfig(length_scale=voice.config.length_scale * pace)
    cues, frame_counts = [], []
    offset_frames = 0
    temporary = outdir / 'narration.tmp'
    with wave.open(str(temporary), 'wb') as output:
        output.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        for item in items:
            progress(0, 'narrate')
            paragraph_start = output.tell()
            for phrase in subtitle_phrases(item['text']):
                start = output.tell()
                for audio in voice.synthesize(phrase, config):
                    output.writeframesraw(audio.audio_int16_bytes)
                if output.tell() == start:
                    raise ValueError('empty_narration')
                cues.append({'start': start / rate, 'end': output.tell() / rate, 'text': phrase})
            frames = math.ceil((output.tell() - paragraph_start) * 25 / rate)
            offset_frames += frames
            if offset_frames / 25 > target:
                raise ValueError('narration_too_long')
            frame_counts.append(frames)
            output.writeframesraw(b'\0\0' * (round(offset_frames * rate / 25) - output.tell()))
    metadata.unlink(missing_ok=True)
    temporary.replace(wav)
    temp_metadata = metadata.with_suffix('.tmp')
    temp_metadata.write_text(json.dumps(dict(key=key,cues=cues,frames=frame_counts),ensure_ascii=False),
                             encoding='utf-8')
    temp_metadata.replace(metadata)
    return cues, frame_counts


def fit_narration(outdir, items, language, target, progress, *, precise=False):
    progress(0, 'narrate')
    voice = VOICE_MODELS[language]
    cues, frames = narration_audio(outdir, items, voice, math.inf, progress)
    measured = sum(frames) / 25
    needs_adjustment = abs(measured - target) > .15 if precise else not matches_target(measured, target)
    if getattr(progress, 'fit_story', False) and needs_adjustment:
        pace = round(max(.85, min(1.15, target / measured)), 3)
        cues, frames = narration_audio(outdir, items, voice, math.inf, progress, pace)
    return cues, frames, measured


def scene_plan(report, items, frame_counts):
    chapters = {c['id']: c for c in report['ai']['chapters']}
    plan = []
    used_by_chapter = dict.fromkeys(chapters, 0)
    remaining_uses = Counter(ref for item in items if not item.get('ranges') for ref in item['sources'])
    for index, (item, frames) in enumerate(zip(items, frame_counts, strict=True)):
        if item.get('ranges'):
            remaining = frames
            for start, end in item['ranges']:
                used = min(remaining, int((end - start) * 25 + 1e-8))
                if used:
                    plan.append((start, used, index, item))
                remaining -= used
                if not remaining:
                    break
            if remaining:
                raise ValueError('story_scene_too_short')
            continue
        evidence = [chapters[ref] for ref in item['sources']]
        available = [int((row['end'] - row['start']) * 25 + 1e-8) - used_by_chapter[row['id']]
                     for row in evidence]
        if sum(available) < frames:
            raise ValueError('story_scene_too_short')
        remaining = frames
        for position, (row, capacity) in enumerate(zip(evidence, available)):
            ref = row['id']
            remaining_uses[ref] -= 1
            used = min(remaining, capacity, max(
                math.ceil(remaining / (len(evidence) - position)),
                remaining - sum(available[position + 1:])))
            if not used:
                continue
            start = row['start'] + used_by_chapter[ref] / 25
            if not remaining_uses[ref]:
                start = scene_start(start, capacity, used, item['text'], report['transcript'],
                                    row.get('frame_times', []))
            plan.append((start, used, index, item))
            used_by_chapter[ref] += used
            remaining -= used

    return plan


def render(path, outdir, report, progress):
    from pipeline import run

    ai = report['ai']
    items = report['approved_story']
    audio = getattr(progress, 'story_audio', None)
    if audio is None and report.get('duration_plan') and items == report.get('draft_story'):
        frame_counts = [round(row['scene_seconds'] * 25) for row in report['duration_plan']]
        with wave.open(str(outdir / 'narration.wav')) as voice:
            if voice.getnframes() != round(sum(frame_counts) * voice.getframerate() / 25):
                raise ValueError('invalid_story_output')
        audio = report['narration_cues'], frame_counts
    if audio is None and report.get('duration_adjustment') and items == report.get('draft_story'):
        cues, frame_counts = narration_audio(outdir, items, VOICE_MODELS[ai['language']], math.inf, progress)
    elif audio is None:
        cues, frame_counts, _ = fit_narration(outdir, items, ai['language'], report['target_seconds'], progress)
    else:
        cues, frame_counts = audio
    measured = sum(frame_counts) / 25
    if not matches_story_duration(measured, report['target_seconds'], report):
        raise ValueError('target_duration_unmet')
    report['paragraph_narration_seconds'] = (
        [row['tts_seconds'] for row in report['duration_plan']] if 'duration_plan' in report
        else [frames / 25 for frames in frame_counts])
    plan = scene_plan(report, items, frame_counts)
    clips, selected = [], []
    for clip_index, (start, frames, index, item) in enumerate(plan):
        clip = outdir / f'clip_{len(clips):05}.mp4'
        mark(progress, 'render', clip_index, len(plan))
        run(['ffmpeg', '-nostdin', '-y', '-v', 'error', '-ss', str(start), '-i', str(path),
             '-map', '0:v:0', '-an', '-vf',
             "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:"
             "force_divisible_by=2,setsar=1,fps=25",
             '-frames:v', str(frames), '-c:v', 'libx264', '-preset', 'veryfast',
             '-pix_fmt', 'yuv420p', str(clip)])
        clips.append(clip)
        selected.append({'start': start, 'end': start + frames / 25, 'narration': item['text'],
                         'sources': item['sources'], 'paragraph': index})
    report['selected'] = selected
    report['narration_seconds'] = sum(cue['end'] - cue['start'] for cue in cues)
    report['narration_cues'] = cues
    ai['voice_model'] = VOICE_MODELS[ai['language']]
    ai['subtitle_alignment'] = 'Measured from the synthesized audio for each phrase.'
    (outdir / 'script.txt').write_text('\n\n'.join(i['text'] for i in report['approved_story']), encoding='utf-8')
    progress(0, 'subtitles')
    write_subtitles(cues, outdir)
    return clips
