"""Plan the source timeline before writing and fit verified narration to each excerpt."""
import math
import wave

import story
from local_ai import matches_output_language

FPS = 25
MAX_REST = 1.5
NARRATION_FAILURES = {
    'story_insufficient_evidence', 'story_narration_unsupported', 'invalid_story_evidence',
    'story_narration_voice', 'ai_output_language', 'story_scene_too_short',
    'target_duration_unmet', 'empty_narration', 'story_request_timeout', 'story_draft_too_long',
}


def plan_slots(evidence, target):
    target_frames = round(target * FPS)
    first_count = min(len(evidence), max(1, math.ceil(target / 9)))
    for count in range(max(1, first_count), len(evidence) + 1):
        base, extra = divmod(target_frames, count)
        slots = []
        for i in range(count):
            frames = base + (i < extra)
            group = evidence[i * len(evidence) // count:(i + 1) * len(evidence) // count]
            candidates = [block for block in group if math.floor((block['end'] - block['start']) * FPS + 1e-8) >= frames]
            if not candidates:
                break
            # Prefer intelligible speech while keeping chronological coverage and unique intervals.
            candidates.sort(key=lambda block: (not bool(block['speech']), not bool(block['sampled_frames'])))
            slots.append((frames, candidates))
        if len(slots) == count:
            return slots
    raise ValueError('story_scene_too_short')


def fit_slot(folder, candidates, frames, lang, progress, accepted, index, target):
    folder.mkdir(parents=True, exist_ok=True)
    seconds = frames / FPS
    rest_frames = min(math.floor(MAX_REST * FPS), math.floor(frames * .20))
    minimum_frames = math.ceil(frames * .91)
    rest = rest_frames / FPS
    planned = seconds - min(.45, rest / 2)
    words = max(1, round(planned * (4.5 if lang == 'vi' else 3.1)))
    reason = 'story_insufficient_evidence'
    for attempt in range(3):
        block = candidates[min(attempt, len(candidates) - 1)]
        evidence = [block]
        if attempt == 2 and block.get('frame_times'):
            evidence = story.visual_blocks(evidence)
        ref = block['sources'][0]
        capacity = math.floor((block['end'] - block['start']) * FPS + 1e-8) / FPS
        limit = min(capacity, seconds + .4, seconds * 1.04)
        schema = story.source_schema({'items': {**story.ITEMS, 'minItems': 1, 'maxItems': 1}}, {ref})
        instruction = (
            f'Write one third-person voiceover passage for this {seconds:.2f}-second excerpt. '
            f'Aim for {words} space-separated words spoken in about {planned:.2f} seconds. '
            'Use short sentences with distinct observations and cite the exact interval ID. '
            'Use only clear speech or visible actions. Preserve uncertainty and omit garbled names, '
            'numbers, speculation and filler. Describe visible action only if speech evidence is absent. '
            'Do not repeat these earlier passages: ' + ' '.join(item['text'] for item in accepted[-2:])
        )
        if lang == 'vi':
            instruction += (' Viết ở ngôi thứ ba. Dùng chủ ngữ như “người giới thiệu” khi phù hợp. '
                            'Không xưng tôi, mình hoặc các bạn. Giữ các ý khác nhau có căn cứ.')
        if not evidence[0]['speech']:
            instruction += ' Do not quote or infer spoken words from frames.'
        if attempt:
            instruction += f' Previous attempt failed with {reason}. Write a new passage for this budget.'
        natural = actual = None
        try:
            story.mark(progress, 'script', index, progress.story_slot_count)
            result = story.synthesis(progress, instruction, evidence, lang, schema, max(180, 4 * words),
                                     keep_alive='90s', repairable=True)
            items = story.validate_items(result.get('items'), {ref})
            if len(items) != 1 or not story.third_person(items[0]['text'], lang):
                raise ValueError('story_narration_voice')
            if not matches_output_language(items[0]['text'], lang):
                raise ValueError('ai_output_language')
            if story.repeated_narration([*accepted, *items]):
                raise ValueError('invalid_story_evidence')
            if not story.narration_supported(items[0], evidence, lang, progress):
                raise ValueError('story_narration_unsupported')
            progress(0, 'narrate')
            cues, counts, natural = story.fit_narration(folder, items, lang, planned, progress, precise=True)
            actual = sum(counts) / FPS
            if actual > limit:
                trimmed = story.trim_narration(items, cues, actual, planned)
                if trimmed and story.narration_supported(trimmed[0], evidence, lang, progress):
                    items = trimmed
                    cues, counts, natural = story.fit_narration(folder, items, lang, planned, progress, precise=True)
                    actual = sum(counts) / FPS
                    story.story_event(progress, slot=index + 1, attempt=attempt + 1, requested_seconds=target,
                                      selected_seconds=seconds, planned_tts_seconds=planned,
                                      actual_tts_seconds=actual, result='trimmed')
            if sum(counts) + rest_frames < minimum_frames or actual > limit:
                raise ValueError('target_duration_unmet')
        except (ValueError, RuntimeError) as exc:
            reason = str(exc)
            if isinstance(exc, RuntimeError) and 'exceeded token limit' in reason:
                reason = 'story_draft_too_long'
            if reason not in NARRATION_FAILURES:
                raise
            if natural:
                words = max(1, round(len(items[0]['text'].split()) * planned / natural))
            story.story_event(progress, slot=index + 1, attempt=attempt + 1, requested_seconds=target,
                              selected_seconds=seconds, planned_tts_seconds=planned,
                              natural_tts_seconds=natural, actual_tts_seconds=actual, result=reason)
        else:
            timeline_frames = max(sum(counts), min(frames, sum(counts) + rest_frames))
            story.story_event(progress, slot=index + 1, attempt=attempt + 1, requested_seconds=target,
                              selected_seconds=timeline_frames / FPS, planned_tts_seconds=planned,
                              natural_tts_seconds=natural, actual_tts_seconds=actual,
                              pause_seconds=timeline_frames / FPS - actual, result='accepted')
            return items[0], cues, folder / 'narration.wav', timeline_frames
    raise ValueError(reason)


def plan_story(outdir, report, lang, progress):
    target = report['target_seconds']
    story.story_event(progress, requested_seconds=target, result='planning')
    evidence = story.collect_evidence(report, progress)
    slots = plan_slots(evidence, target)
    progress.story_slot_count = len(slots)
    items, timings, cues, audio = [], [], [], []
    offset = 0
    for index, (frames, candidates) in enumerate(slots):
        item, local_cues, path, actual_frames = fit_slot(outdir / 'story-parts' / str(index), candidates,
                                                        frames, lang, progress, items, index, target)
        frames = actual_frames
        items.append(item)
        audio.append((path, frames))
        cues.extend({**cue, 'start': cue['start'] + offset / FPS, 'end': cue['end'] + offset / FPS}
                    for cue in local_cues)
        timings.append({'sources': item['sources'], 'scene_seconds': frames / FPS,
                        'tts_seconds': local_cues[-1]['end'],
                        'pause_seconds': frames / FPS - local_cues[-1]['end']})
        offset += frames
    overview = ' '.join(story.subtitle_phrases(item['text'])[0]
                        for item in (items if len(items) == 1 else [items[0], items[-1]]))
    report['ai'].update(language=lang, overview=overview)
    report.update(algorithm='editorial-timeline-v2', draft_story=items, text_summary=overview,
                  draft_scripts=[item['text'] for item in items], duration_plan=timings,
                  output_kind='ai_narration', narration_cues=cues)
    progress(0, 'validate_story')
    approval = story.automatic_approval(report)
    frame_counts = [frames for _, frames in audio]
    story.scene_plan(report, approval['approved'], frame_counts)
    temporary = outdir / 'planned-narration.tmp'
    with wave.open(str(temporary), 'wb') as voice:
        offset_frames = 0
        for index, (path, frames) in enumerate(audio):
            with wave.open(str(path)) as section:
                if index == 0:
                    voice.setparams(section.getparams())
                voice.writeframesraw(section.readframes(section.getnframes()))
            offset_frames += frames
            remaining = round(voice.getframerate() * offset_frames / FPS) - voice.tell()
            if remaining > 0:
                voice.writeframesraw(b'\0\0' * remaining)
    temporary.replace(outdir / 'narration.wav')
    story.story_event(progress, requested_seconds=target, selected_seconds=sum(frame_counts) / FPS,
                      actual_tts_seconds=sum(row['tts_seconds'] for row in timings),
                      pause_seconds=sum(row['pause_seconds'] for row in timings), result='planned')
    progress.story_audio = cues, frame_counts
    progress.story_approval = approval
