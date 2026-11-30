import json, os, sys, time, traceback
from pathlib import Path
from psycopg.types.json import Jsonb
from db import DATA, query, execute, now, connect
from pipeline import AudioNotApplicable, process, probe, source_digest, youtube_url
from duration import validate_target

def main(job_id):
    job=query('SELECT j.*,v.path,v.url,v.owner FROM jobs j JOIN videos v ON v.id=j.video_id WHERE j.id=%s',(job_id,),True)
    outdir=DATA/'jobs'/job_id; outdir.mkdir(parents=True,exist_ok=True)
    failure_stage='starting'
    last_log=0.
    stage_started=now()
    stage_clock=time.monotonic()
    stage_seconds={}
    def update(value,stage,completed=None,total=None):
        nonlocal failure_stage,last_log,stage_started,stage_clock
        current=time.monotonic()
        updated=now()
        if stage!=failure_stage:
            stage_seconds[failure_stage]=stage_seconds.get(failure_stage,0)+current-stage_clock
            stage_clock=current
            stage_started=updated
        if stage!=failure_stage or current-last_log>=30:
            print(f'{updated.isoformat()} job={job_id} stage={stage} parts={completed}/{total}',flush=True)
            last_log=current
        failure_stage=stage
        if job.get('mode')=='review_story':
            temporary=outdir/'progress.tmp'
            temporary.write_text(json.dumps(dict(stage=stage,completed=completed,total=total,
                updated=updated.isoformat(),stage_started=stage_started.isoformat())),encoding='utf-8')
            try:
                temporary.replace(outdir/'progress.json')
            except PermissionError:
                # A status request may have the old file open on Windows.
                pass
        execute("UPDATE jobs SET progress=%s,stage=%s WHERE id=%s AND state='running'",(value,stage,job_id))
    def progress(value,stage):
        update(value,stage)
    progress.parts=lambda stage, completed, total: update(int(100*completed/total),stage,completed,total)
    if job.get('mode')=='review_story':
        progress.cache_dir=DATA/'videos'/job['video_id']/'story-cache'
        progress.gemini_upload_dir=DATA/'gemini-uploads'
        progress.fit_story=job['auto_render']
        progress.output_language=job['output_language'] if job['auto_render'] else None
        progress.metrics=lambda stats: print(f'{now().isoformat()} job={job_id} ollama={json.dumps(stats)}',flush=True)
        rejected_total = 0
        def story_diagnostic(event):
            nonlocal rejected_total
            rejected_total += event.get('rejected_sentences', 0)
            print(f'{now().isoformat()} job={job_id} evidence={json.dumps(event)} '
                  f'rejected_sentences_total={rejected_total}', flush=True)
        progress.story_diagnostic = story_diagnostic
    begin=time.perf_counter()
    try:
        if job.get('batch_id') and (not job['path'] or not Path(job['path']).is_file()):
            raise ValueError('experiment_source_missing')
        target = validate_target(job['target']) if job['path'] else None
        path=job['path']
        if not path:
            progress(2,'download')
            import yt_dlp
            folder=DATA/'videos'/job['video_id']; folder.mkdir(parents=True,exist_ok=True)
            max_bytes=int(os.getenv('VF_MAX_UPLOAD_MB','500'))*1024**2
            def hook(d):
                if d.get('downloaded_bytes',0)>max_bytes: raise ValueError('file_too_large')
            opts={'format':'bv*[height<=720]+ba/b[height<=720]','merge_output_format':'mp4','noplaylist':True,
                  'outtmpl':str(folder/'source.%(ext)s'),'max_filesize':max_bytes,'socket_timeout':30,
                  'retries':0,'extractor_retries':0,'fragment_retries':0,'quiet':True,'noprogress':True,
                  'progress_hooks':[hook], 'js_runtimes':{'deno':{},'node':{}}}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info=ydl.extract_info(youtube_url(job['url']),download=False,process=False)
                if info.get('is_live') or not info.get('duration') or info['duration']>int(os.getenv('VF_MAX_DURATION','7200')):
                    raise ValueError('video_too_long')
                execute("UPDATE videos SET duration=%s WHERE id=%s AND path IS NULL",
                        (info['duration'],job['video_id']))
                target = validate_target(job['target'], info['duration'])
                ydl.process_ie_result(info,download=True)
            candidates=[p for p in folder.glob('source.*') if p.suffix in ('.mp4','.webm','.mkv')]
            if not candidates: raise ValueError('download_failed')
            path=str(max(candidates,key=lambda p:p.stat().st_size))
            if Path(path).stat().st_size>max_bytes: raise ValueError('file_too_large')
            meta=probe(path)
            execute("UPDATE videos SET path=%s,duration=%s,title=CASE WHEN title='YouTube video' THEN %s ELSE title END WHERE id=%s",(path,meta['duration'],info.get('title','YouTube')[:200],job['video_id']))
        options = {}
        if job.get('experiment_source_digest'):
            if source_digest(path) != job['experiment_source_digest']:
                raise ValueError('experiment_source_changed')
            begin = time.perf_counter()
        if job.get('experiment_segment_seconds') is not None:
            options['segment_seconds'] = job['experiment_segment_seconds']
        output,report=process(path,outdir,job['mode'],target,progress,approved_scripts=job.get('review_scripts'), **options)
        if output is None and job.get('auto_render') and job['mode']=='review_story':
            from story import automatic_approval
            progress(0,'validate_story')
            approval = getattr(progress, 'story_approval', None) or automatic_approval(report)
            with connect() as c:
                eligible = c.execute("""UPDATE jobs SET review_scripts=%s,report=%s,output_language=%s
                    WHERE id=%s AND state='running' AND cancel=0 AND deleted=0 RETURNING id""",
                    (Jsonb(approval),str(outdir/'analysis.json'),report['ai']['language'],job_id)).fetchone()
            if not eligible:
                return 0
            output, report = process(path,outdir,job['mode'],target,progress,approved_scripts=approval)
        if output is None:
            if job['auto_render']:
                raise ValueError('story_insufficient_evidence')
            execute("UPDATE jobs SET state='awaiting_review',stage='awaiting_review',report=%s,elapsed=%s,output_language=%s WHERE id=%s AND state='running' AND cancel=0 AND deleted=0",
                    (str(outdir/'analysis.json'),report['analysis_elapsed'],(report.get('ai') or {}).get('language'),job_id))
            return 0
        if not Path(output).is_file() or not Path(output).stat().st_size:
            raise ValueError('invalid_story_output')
        if job.get('mode') == 'review_story':
            progress.story_diagnostic({
                'requested_seconds': target, 'output_seconds': report.get('output_duration'),
                'result': 'verified_output', 'output_kind': report.get('output_kind', 'ai_narration'),
            })
        if (report.get('ai') or {}).get('provider') != 'gemini':
            progress(99,'export')
        from pipeline import evaluate_report
        with connect() as c:
            current=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(job_id,)).fetchone()
            if current['state']!='running' or current['cancel'] or current['deleted']:
                return 0
            prior_elapsed=(job['elapsed'] or 0) if job.get('review_scripts') else 0
            report['elapsed']=prior_elapsed+time.perf_counter()-begin
            if (report.get('ai') or {}).get('provider') == 'gemini':
                stages = dict(stage_seconds)
                stages[failure_stage] = stages.get(failure_stage, 0) + time.monotonic()-stage_clock
                report['stage_seconds'] = stages
            if current.get('reference') and not current.get('batch_id'):
                report['metrics']=evaluate_report(report,current['reference'])
                report['metrics']['evaluated_at']=now().isoformat()
            temporary=outdir/'report.tmp'
            temporary.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            temporary.replace(outdir/'report.json')
            c.execute("UPDATE jobs SET state='done',stage='done',progress=100,output=%s,report=%s,elapsed=%s,finished=%s,output_language=%s WHERE id=%s",
                      (str(output),str(outdir/'report.json'),report['elapsed'],now(),
                       (report.get('ai') or {}).get('language') or job.get('output_language'),job_id))
    except AudioNotApplicable as exc:
        execute("""UPDATE jobs SET state='not_applicable',stage='not_applicable',error=%s,finished=%s
                    WHERE id=%s AND state='running' AND cancel=0 AND deleted=0""", (str(exc),now(),job_id))
        return 0
    except Exception as exc:
        from gemini_ai import GeminiError
        message=str(exc)
        if isinstance(exc, GeminiError) or message == 'gemini_output':
            error=message
        elif message in ('invalid_target', 'target_exceeds_source', 'target_duration_unmet', 'experiment_source_missing', 'experiment_source_changed'):
            error=message
        elif failure_stage=='download':
            diagnostic=message.casefold()
            if 'http error 429' in diagnostic or 'too many requests' in diagnostic:
                error='youtube_rate_limited'
            elif 'sign in to confirm' in diagnostic or 'not a bot' in diagnostic:
                error='youtube_verification_required'
            elif message in ('video_too_long','file_too_large'):
                error=message
            else:
                error='youtube_download_failed'
        elif message=='no_speech': error='no_speech'
        elif message=='ai_output_language': error='ai_output_language'
        elif message=='ollama_unavailable': error='ollama_unavailable'
        elif message.startswith('Ollama HTTP '):
            error='ollama_repeat_limit' if 'token repeat limit reached' in message.casefold() else 'ollama_generate_failed'
        elif 'local cache' in message or 'local_files_only' in message: error='whisper_missing'
        elif message in ('narration_too_long', 'story_scene_too_short',
                        'invalid_story_evidence', 'story_narration_voice', 'story_draft_too_long',
                        'story_request_timeout', 'story_language_uncertain', 'story_insufficient_evidence',
                        'story_narration_unsupported', 'invalid_story_output', 'empty_narration'): error=message
        elif 'Narration exceeds scene duration' in message: error='narration_too_long'
        else: error='processing_failed'
        from story import MODE
        if job.get('mode') == MODE:
            frames = '\n'.join(f'{Path(frame.filename).name}:{frame.lineno} {frame.name}'
                               for frame in traceback.extract_tb(exc.__traceback__))
            details = f'job={job_id} stage={failure_stage} error={error} type={type(exc).__name__}\n{frames}\n'
        else:
            details = traceback.format_exc()
        (outdir/'error.log').write_text(details, encoding='utf-8')
        checkpoint = outdir/'analysis.json'
        recovery_report = str(checkpoint) if job.get('mode')==MODE and checkpoint.is_file() else None
        execute("UPDATE jobs SET state='failed',stage=%s,error=%s,elapsed=%s,finished=%s,report=COALESCE(%s,report) WHERE id=%s AND state='running' AND cancel=0 AND deleted=0",
                (failure_stage,error,time.perf_counter()-begin,now(),recovery_report,job_id))
        return 1
    return 0

if __name__=='__main__': sys.exit(main(sys.argv[1]))
