"""Interpretable research baseline: histogram visual change + acoustic RMS/flux + TF-IDF.
No claim of a new trained architecture. See ALGORITHM.md for limitations.
"""
import json, math, os, re, subprocess, time, wave
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import numpy as np
from duration import matches_target, validate_target
MODES = ('visual', 'audio', 'text', 'fusion', 'adaptive')
USER_MODES = ('ai', 'review', 'ai_en', 'review_en', 'fusion')

def runtime_versions():
    import platform
    from importlib.metadata import version, PackageNotFoundError
    result={'python':platform.python_version(),'platform':platform.system()}
    for name in ('numpy','opencv-python-headless','scikit-learn','faster-whisper','yt-dlp'):
        try: result[name]=version(name)
        except PackageNotFoundError: result[name]=None
    return result

def youtube_url(value):
    try:
        u = urlparse(value.strip())
        if u.scheme != 'https' or u.username or u.password or u.port not in (None,443): raise ValueError()
        host = (u.hostname or '').lower()
        if host == 'youtu.be': ident = u.path.strip('/')
        elif host in ('youtube.com','www.youtube.com','m.youtube.com'):
            if u.path == '/watch': ident = parse_qs(u.query).get('v',[''])[0]
            elif u.path.startswith(('/shorts/','/embed/')): ident = u.path.split('/')[2]
            else: raise ValueError()
        else: raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}',ident): raise ValueError()
        return 'https://www.youtube.com/watch?v='+ident
    except (ValueError,IndexError): raise ValueError('youtube_invalid')

def run(args, timeout=3600, *, cwd=None):
    p = subprocess.run(args, capture_output=True, timeout=timeout, cwd=cwd)
    if p.returncode:
        raise RuntimeError(p.stderr.decode('utf-8',errors='replace')[-2000:])
    return p.stdout

def probe(path, min_duration=2):
    info=json.loads(run(['ffprobe','-v','error','-show_format','-show_streams','-of','json',str(path)],60))
    videos=[s for s in info['streams'] if s['codec_type']=='video']
    duration=float(info.get('format',{}).get('duration',0))
    if not videos or not math.isfinite(duration) or duration < min_duration: raise ValueError('invalid_video')
    if duration > int(os.getenv('VF_MAX_DURATION','7200')): raise ValueError('video_too_long')
    video_length = videos[0].get('duration')
    video_duration = float(video_length) if video_length not in (None, 'N/A') else duration
    return {'duration':duration,'audio':any(s['codec_type']=='audio' for s in info['streams']),
            'video_duration': min(duration, video_duration) if video_duration > 0 else duration,
            'width':videos[0]['width'],'height':videos[0]['height']}

def normalize(a):
    a=np.asarray(a,dtype=float)
    if not len(a): return a
    lo,hi=np.percentile(a,[5,95])
    return np.clip((a-lo)/(hi-lo),0,1) if hi-lo>1e-9 else np.zeros_like(a)

def select_segments(rows, budget):
    """Greedy score density; exact remaining time; preserve source order, deterministic ties."""
    selected=[]; remaining=float(budget)
    for r in sorted(rows,key=lambda x:(-x['score'],x['start'])):
        if remaining < .1: break
        length=min(r['end']-r['start'],remaining)
        if length <= 0: continue
        selected.append({**r,'end':r['start']+length})
        remaining-=length
    return sorted(selected,key=lambda x:x['start'])

def interval_metrics(pred, ref, duration):
    def merge(items):
        checked=[]
        for item in items:
            if len(item)!=2: raise ValueError('invalid_reference')
            a,b=map(float,item)
            if not all(math.isfinite(x) for x in (a,b)) or not 0<=a<b<=duration: raise ValueError('invalid_reference')
            checked.append((a,b))
        out=[]
        for a,b in sorted(checked):
            if out and a<=out[-1][1]: out[-1][1]=max(out[-1][1],b)
            else: out.append([a,b])
        return out
    p,r=merge(pred),merge(ref)
    hit=sum(max(0,min(b,d)-max(a,c)) for a,b in p for c,d in r)
    plen=sum(b-a for a,b in p); rlen=sum(b-a for a,b in r)
    precision=hit/plen if plen else 0; recall=hit/rlen if rlen else 0
    return {'precision':precision,'recall':recall,'f1':2*precision*recall/(precision+recall) if precision+recall else 0}

def rouge1(pred, ref):
    from collections import Counter
    a,b=Counter(re.findall(r'\w+',pred.lower())),Counter(re.findall(r'\w+',ref.lower()))
    hit=sum((a&b).values()); p=hit/sum(a.values()) if a else 0; r=hit/sum(b.values()) if b else 0
    return {'precision':p,'recall':r,'f1':2*p*r/(p+r) if p+r else 0}


def evaluate_report(report, reference):
    """Compute only metrics supported by supplied annotations and generated text."""
    intervals=reference['intervals']; text=reference['text']
    return {'temporal':interval_metrics([[s['start'],s['end']] for s in report['selected']],intervals,report['source_duration']) if intervals else None,
            'rouge1':rouge1(report['text_summary'],text) if text and report['text_summary'].strip() else None,
            'reference_intervals':intervals,'reference_text':text}

def visual_features(path, outdir, rows, window, progress, cv2):
    score=np.zeros(len(rows))
    previous=None
    raw_path=outdir/'visual_frames.bgr'
    sampled=None
    capture=None
    try:
        if window.is_integer():
            # A single decode pass avoids reopening an AV1 keyframe for each second.
            threads=str(min(4,max(1,int(os.getenv('VF_CPU_THREADS','4')))))
            run(['ffmpeg','-nostdin','-y','-v','error','-threads',threads,'-i',str(path),
                 '-map','0:v:0','-an','-filter_threads','1','-vf','fps=1:start_time=0:round=up,scale=160:90',
                 '-pix_fmt','bgr24','-f','rawvideo',str(raw_path)])
            sampled=raw_path.open('rb')
        else:
            capture=cv2.VideoCapture(str(path))
        for k,row in enumerate(rows):
            diffs=[]
            for second in np.arange(row['start'],row['end'],1):
                if sampled is not None:
                    raw=sampled.read(160*90*3)
                    if len(raw)!=160*90*3:
                        break
                    frame=np.frombuffer(raw,dtype=np.uint8).reshape(90,160,3)
                else:
                    capture.set(cv2.CAP_PROP_POS_MSEC,float(second)*1000)
                    ok,frame=capture.read()
                    if not ok:
                        continue
                    frame=cv2.resize(frame,(160,90))
                hsv=cv2.cvtColor(frame,cv2.COLOR_BGR2HSV)
                hist=cv2.calcHist([hsv],[0,1],None,[16,16],[0,180,0,256])
                cv2.normalize(hist,hist)
                if previous is not None:
                    diffs.append(cv2.compareHist(previous,hist,cv2.HISTCMP_BHATTACHARYYA))
                previous=hist
            if diffs:
                score[k]=np.mean(diffs)
            if k%20==0:
                progress(0,'visual')
    finally:
        if sampled is not None:
            sampled.close()
        if capture is not None:
            capture.release()
        raw_path.unlink(missing_ok=True)
    return normalize(score)


class AudioNotApplicable(ValueError):
    """The audio-only method cannot rank this source."""


def source_digest(path):
    from hashlib import file_digest
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def segment_window():
    value = float(os.getenv('VF_SEGMENT_SECONDS', '5'))
    if not 1 <= value <= 30:
        raise ValueError('VF_SEGMENT_SECONDS must be 1..30')
    return value


def process(path, outdir, mode, target, progress, approved_scripts=None, *, fallback_reason=None, segment_seconds=None):
    import story
    if mode == story.MODE:
        return story.process(path, Path(outdir), target, progress, approved_scripts)
    requested_target=validate_target(target)
    checkpoint = Path(outdir)/'analysis.json'
    if mode.startswith('review') and approved_scripts is not None:
        report = json.loads(checkpoint.read_text(encoding='utf-8'))
        validate_target(requested_target, report['source_duration'])
        report['requested_target_seconds'] = requested_target
        report['approved_scripts'] = approved_scripts
        return finish_result(path, Path(outdir), report, progress)
    requested_mode=mode
    ai_enabled=mode in ('ai','review','ai_en','review_en')
    review=mode.startswith('review')
    summary_language='en' if mode.endswith('_en') else 'vi'
    if ai_enabled:
        from local_ai import check_ready
        check_ready(review,summary_language)
        mode='fusion'
    started=time.perf_counter(); outdir=Path(outdir); outdir.mkdir(parents=True,exist_ok=True)
    progress(0, 'read')
    meta=probe(path)
    duration=meta.get('video_duration', meta['duration']) if fallback_reason else meta['duration']
    target=validate_target(requested_target, duration)
    window=segment_window() if segment_seconds is None else float(segment_seconds)
    if mode=='audio' and not meta['audio']: raise AudioNotApplicable('audio_track_missing')
    rows=[{'start':float(t),'end':min(float(t+window),duration)} for t in np.arange(0,duration,window)]
    n=len(rows); visual=np.zeros(n); acoustic=np.zeros(n); reliability=np.zeros(n); transcript=[]; warnings=[]
    transcript_language=None
    # Each mode only computes the modalities it uses: timings include extraction, ASR and render.
    if mode not in ('text','audio'):
        import cv2
        progress(0,'visual')
        visual=visual_features(path,outdir,rows,window,progress,cv2)
    wav=outdir/'audio.wav'
    if meta['audio'] and mode!='visual':
        progress(27,'audio')
        try:
            run(['ffmpeg','-nostdin','-y','-v','error','-i',str(path),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(wav)])
            with wave.open(str(wav)) as f:
                signal=np.frombuffer(f.readframes(f.getnframes()),dtype=np.int16).astype(np.float32)/32768
        except (RuntimeError, wave.Error, EOFError) as exc:
            if mode!='audio':
                raise
            wav.unlink(missing_ok=True)
            raise AudioNotApplicable('audio_signal_missing') from exc
        if mode=='audio' and (not signal.size or not np.any(signal)):
            wav.unlink(missing_ok=True)
            raise AudioNotApplicable('audio_signal_missing')
        # Independent acoustic information: RMS + positive changes in frame RMS.
        for k,r in enumerate(rows):
            x=signal[int(r['start']*16000):int(r['end']*16000)]
            if len(x):
                frames=[np.sqrt(np.mean(x[j:j+800]**2)) for j in range(0,len(x),800)]
                acoustic[k]=np.sqrt(np.mean(x*x))+.5*np.mean(np.maximum(0,np.diff(frames))) if len(frames)>1 else frames[0]
        acoustic=normalize(acoustic)
        if mode!='audio':
            progress(35,'transcribe')
            from faster_whisper import WhisperModel
            model=WhisperModel(os.getenv('VF_WHISPER_MODEL','base'),device='cpu',compute_type='int8',cpu_threads=int(os.getenv('VF_CPU_THREADS','4')),local_files_only=True)
            segments,info=model.transcribe(signal,beam_size=3,vad_filter=True,language=None)
            transcript_language=info.language
            for s in segments:
                transcript.append({'start':s.start,'end':s.end,'text':s.text.strip(),'confidence':float(np.clip(math.exp(s.avg_logprob)*(1-s.no_speech_prob),0,1))})
                progress(min(62,35+int(27*s.end/duration)),'transcribe')
            del model
    elif mode!='visual': warnings.append('no_audio')
    texts=[]
    for k,r in enumerate(rows):
        seg=[s for s in transcript if s['start']<r['end'] and s['end']>r['start']]
        texts.append(' '.join(s['text'] for s in seg))
        reliability[k]=np.mean([s['confidence'] for s in seg]) if seg else 0
    language=np.zeros(n)
    if any(texts):
        from sklearn.feature_extraction.text import TfidfVectorizer
        try:
            matrix=TfidfVectorizer(ngram_range=(1,2),sublinear_tf=True,max_features=12000).fit_transform(texts)
            centroid=np.asarray(matrix.mean(axis=0)).ravel(); norm=np.linalg.norm(centroid)
            language=normalize(np.asarray(matrix@centroid).ravel()/max(norm,1e-9))
        except ValueError: warnings.append('empty_vocabulary')
    elif mode=='text': raise ValueError('no_speech')
    elif mode not in ('visual','audio'): warnings.append('no_speech_fallback')
    progress(66,'score')
    for k,r in enumerate(rows):
        if mode=='visual': weights=np.array([1.,0,0])
        elif mode=='audio': weights=np.array([0.,1,0])
        elif mode=='text': weights=np.array([0.,0,1])
        else:
            weights=np.array([.3,.2 if meta['audio'] else 0,.5 if any(texts) else 0])
            if mode=='adaptive': weights[2]*=reliability[k]
            weights=weights/weights.sum()
        r.update(visual=float(visual[k]),audio=float(acoustic[k]),language=float(language[k]),
                 confidence=float(reliability[k]),weights=weights.tolist(),text=texts[k],
                 score=float(np.dot(weights,[visual[k],acoustic[k],language[k]])))
    ai=None
    if ai_enabled:
        from local_ai import analyze, select_diverse
        ai=analyze(path,duration,transcript,rows,target,progress,summary_language)
        selected=select_diverse(rows,target)
    else:
        selected=select_segments(rows,target)
    report={'algorithm':'local-semantic-fusion-v2' if ai_enabled else 'histogram-rms-tfidf-v1',
            'mode':requested_mode,'source_duration':duration,'target_seconds':target,
            'requested_target_seconds':requested_target,'segment_seconds':window,
            'cpu_threads':int(os.getenv('VF_CPU_THREADS','4')),
            'modalities':{'visual':mode not in ('text','audio'),'audio':mode not in ('text','visual') and meta['audio'],
                          'language':mode!='visual' and bool(transcript)},
            'whisper_model':os.getenv('VF_WHISPER_MODEL','base') if mode not in ('visual','audio') and meta['audio'] else None,
            'warnings':warnings,'segments':rows,'selected':selected,'transcript':transcript,
            'transcript_language':transcript_language,
            'text_summary':' '.join(s['text'] for s in transcript if any(s['start']<r['end'] and s['end']>r['start'] for r in selected)),
            'metrics':None,'runtime':runtime_versions(),'analysis_elapsed':time.perf_counter()-started,
            'completion':'fallback' if warnings else 'full'}
    if ai:
        report['ai']=ai
        report['text_summary']=ai['overview']
    wav.unlink(missing_ok=True)
    if review:
        from local_ai import draft_scripts
        progress(0, 'script')
        report['draft_scripts']=draft_scripts(selected, ai)
        checkpoint.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        return None, report
    if fallback_reason:
        report.update(output_kind='source_fallback', completion='fallback',
                      fallback_reason=fallback_reason, source_has_audio=meta['audio'])
        report['warnings'].append(fallback_reason)
        diagnostic = getattr(progress, 'story_diagnostic', None)
        if diagnostic:
            diagnostic({'requested_seconds': target,
                        'selected_seconds': sum(r['end'] - r['start'] for r in selected),
                        'planned_tts_seconds': 0, 'actual_tts_seconds': 0,
                        'result': 'source_fallback', 'reason': fallback_reason})
    return finish_result(path, outdir, report, progress)


def finish_result(path, outdir, report, progress):
    from duration import matches_story_duration
    from story import MODE
    started=time.perf_counter()
    requested_mode=report['mode']; review=requested_mode.startswith('review')
    story_mode=requested_mode == MODE
    source_fallback=report.get('output_kind') == 'source_fallback'
    ai=report.get('ai'); ai_enabled=bool(ai)
    selected=report['selected']; transcript=report['transcript']
    if not story_mode:
        progress(85 if ai_enabled else 70,'render')
    clips=[]
    # Uniform H.264/AAC output, even dimensions, <=720p; deterministic ordered clip concatenation.
    if review:
        if story_mode:
            from story import render
            clips = render(path, outdir, report, progress)
            selected = report['selected']
        else:
            from local_ai import narrated_clips
            clips=narrated_clips(path,outdir,selected,ai,progress,report['approved_scripts'])
    for k,r in enumerate([] if review else selected):
        clip=outdir/f'clip_{k:05d}.mp4'; clips.append(clip)
        args=['ffmpeg','-nostdin','-y','-v','error','-ss',str(r['start']),'-i',str(path),'-t',str(r['end']-r['start']),
              '-map','0:v:0','-map','0:a:0?','-vf',"scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
              '-c:v','libx264','-preset','veryfast','-crf','23','-pix_fmt','yuv420p','-r','25','-c:a','aac','-ar','48000','-ac','2',str(clip)]
        run(args); progress((85 if ai_enabled else 70)+int((11 if ai_enabled else 24)*(k+1)/len(selected)),'render')
    listing=outdir/'concat.txt'; listing.write_text('\n'.join("file '"+p.name+"'" for p in clips),encoding='utf-8')
    output=outdir/'summary.mp4'
    candidate=outdir/'summary.pending.mp4' if story_mode or source_fallback else output
    progress(0, 'export' if story_mode else 'render')
    mux = ['-c','copy']
    if story_mode:
        narration = outdir/'narration.wav'
        mux = ['-i',str(narration),'-i',str(outdir/'subtitles.srt'),
               '-map','0:v:0','-map','1:a:0','-map','2:s:0',
               '-c:v','copy','-c:a','aac','-c:s','mov_text']
    run(['ffmpeg','-nostdin','-y','-v','error','-f','concat','-safe','1','-i',str(listing),*mux,'-movflags','+faststart',str(candidate)])
    if story_mode and report.get('subtitle_options', {}).get('burn'):
        options = report['subtitle_options']
        size = {'small': 13, 'medium': 17, 'large': 21}[options['size']]
        color = {'white': '&H00FFFFFF', 'yellow': '&H0065EAFF'}[options['color']]
        border = {'outline': 1, 'box': 3}[options['background']]
        position = {'top': 8, 'bottom': 2}[options['position']]
        style = (f"FontName=Arial,FontSize={size},PrimaryColour={color},"
                 f"OutlineColour=&H00000000,BackColour=&H40000000,BorderStyle={border},"
                 f"Outline=2,Shadow=0,Alignment={position},MarginV=22,MarginL=32,MarginR=32")
        captioned = outdir/'captioned.mp4'
        run(['ffmpeg','-nostdin','-y','-v','error','-i',str(candidate.resolve()),
             '-vf',f"subtitles=subtitles.srt:force_style='{style}'",
             '-c:v','libx264','-preset','veryfast','-pix_fmt','yuv420p','-c:a','copy',
             '-movflags','+faststart',str(captioned.resolve())], cwd=outdir)
        candidate = captioned
    result_duration=probe(candidate, min_duration=.1)['duration']
    requested = report.get('requested_target_seconds', report['target_seconds'])
    if not matches_target(result_duration, requested) and not (
            story_mode and matches_story_duration(result_duration, requested, report)):
        raise ValueError('target_duration_unmet')
    if story_mode or source_fallback:
        streams = json.loads(run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,duration',
                                  '-of', 'json', str(candidate)], 60))['streams']
        required = {'video'}
        if story_mode or report.get('source_has_audio'):
            required.add('audio')
        if story_mode and not report.get('subtitle_options', {}).get('burn'):
            required.add('subtitle')
        durations = {stream['codec_type']: float(stream.get('duration', 0)) for stream in streams}
        if (not required <= durations.keys() or any(durations[kind] <= 0 for kind in required)
                or ('audio' in required and abs(durations['video'] - durations['audio']) > .12)
                or (not matches_target(durations.get('video', 0), requested)
                    and not (story_mode and matches_story_duration(durations.get('video', 0),
                                                                  requested, report)))):
            raise ValueError('invalid_story_output')
        run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(candidate),
             '-map', '0:v:0', '-map', '0:a:0?', '-f', 'null', '-'])
        if 'subtitle' in required:
            decoded = run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(candidate),
                           '-map', '0:s:0', '-f', 'srt', '-'])
            if b'-->' not in decoded:
                raise ValueError('invalid_story_output')
        candidate.replace(output)
    report.update(output_duration=result_duration,elapsed=report['analysis_elapsed']+time.perf_counter()-started)
    if ai:
        report['ai']=ai
        report['text_summary']=ai['overview']
        summary = ai['overview']
        if not story_mode:
            summary += '\n\n'+'\n\n'.join(f"[{b['start']:.1f}–{b['end']:.1f}s] {b['summary']}" for b in ai['chapters'])
        (outdir/'summary.txt').write_text(summary,encoding='utf-8')
        if not review:
            from local_ai import write_subtitles
            cues=[]; offset=0.
            for r in selected:
                for item in transcript:
                    a=max(r['start'],item['start']); b=min(r['end'],item['end'])
                    if b>a: cues.append({'start':offset+a-r['start'],'end':offset+b-r['start'],'text':item['text']})
                offset+=r['end']-r['start']
            write_subtitles(cues,outdir)
    (outdir/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    if not ai:
        (outdir/'summary.txt').write_text(report['text_summary'],encoding='utf-8')
        from local_ai import write_subtitles
        cues=[]; offset=0.
        for row in selected:
            for item in transcript:
                a=max(row['start'],item['start']); b=min(row['end'],item['end'])
                if b>a: cues.append({'start':offset+a-row['start'],'end':offset+b-row['start'],'text':item['text']})
            offset+=row['end']-row['start']
        write_subtitles(cues,outdir)
    for p in clips+[listing]: p.unlink(missing_ok=True)
    return output, report
