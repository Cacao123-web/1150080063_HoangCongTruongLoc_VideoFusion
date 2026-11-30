"""Admin workspace for comparing clip selection methods on one source."""
import csv
import io
import json
import math
import re
import time
import uuid
from datetime import timedelta
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Lock

from flask import abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from psycopg.types.json import Jsonb

from db import DATA, audit, connect, now, query
from duration import clock
from experiment_evaluation import ACTIVE, EVALUATION_TIMEOUT_SECONDS, enqueue, rouge_f1
from pipeline import MODES, evaluate_report, interval_metrics, probe, run, segment_window, source_digest


SOURCE_FROM = "FROM videos v JOIN users u ON u.id=v.owner WHERE v.deleted=0"
BATCH_FROM = """FROM jobs j JOIN videos v ON v.id=j.video_id
                JOIN users u ON u.id=v.owner
                WHERE j.batch_id IS NOT NULL AND j.deleted=0 AND v.deleted=0"""
SOURCE_ERRORS = {
    'not_downloaded': ('Video YouTube chưa có tệp nguồn trên máy chủ.', 'The YouTube source has not been downloaded.'),
    'missing': ('Tệp nguồn bị thiếu, rỗng hoặc không truy cập được.', 'The source file is missing, empty or inaccessible.'),
    'unreadable': ('Không đọc được tệp nguồn hoặc thời lượng quá ngắn.', 'The source is unreadable or too short.'),
    'too_long': ('Video vượt giới hạn thời lượng của máy chủ.', 'The video exceeds the server duration limit.'),
    'probe_unavailable': ('Máy chủ chưa thể kiểm tra nguồn bằng FFprobe.', 'The server could not check the source with FFprobe.'),
}
EXPERIMENT_NAMES = {
    'visual': ('Chỉ hình ảnh', 'Visual only'),
    'audio': ('Chỉ âm thanh', 'Audio only'),
    'text': ('Chỉ ngôn ngữ', 'Language only'),
    'fusion': ('Kết hợp ba nguồn — trọng số cố định', 'Fixed-weight three-source fusion'),
    'adaptive': ('Kết hợp thích ứng', 'Adaptive fusion'),
}
RUN_ERRORS = {
    'audio_track_missing': ('Nguồn không có track âm thanh.', 'The source has no audio track.'),
    'audio_signal_missing': ('Nguồn không có tín hiệu âm thanh đọc được.', 'The source has no usable audio signal.'),
    'experiment_source_changed': ('Nội dung nguồn đã thay đổi sau khi tạo nhóm.', 'The source content changed after this group was created.'),
    'no_speech': ('Không nhận dạng được lời nói trong video.', 'No speech was recognized in the video.'),
    'whisper_missing': ('Thiếu mô hình Whisper cục bộ.', 'The local Whisper model is missing.'),
    'processing_failed': ('Xử lý thất bại. Kiểm tra công cụ và mô hình cục bộ trước khi thử lại.', 'Processing failed. Check the local tools and models before retrying.'),
    'worker_failed': ('Bộ xử lý dừng giữa chừng.', 'The worker stopped before completing the run.'),
    'server_restarted': ('Máy chủ khởi động lại trong khi chạy.', 'The server restarted during the run.'),
    'job_timeout': ('Phương pháp vượt thời gian xử lý cho phép.', 'The method reached the processing time limit.'),
    'target_duration_unmet': ('Không tạo được đầu ra đủ gần thời lượng yêu cầu.', 'The output could not match the requested duration closely enough.'),
}
EMPTY_REFERENCE = {'intervals': [], 'text': ''}
SCORE_ISSUES = {
    'missing_selected': ('Thiếu các đoạn nguồn đã chọn.', 'Selected source intervals are missing.'),
    'invalid_selected': ('Các đoạn nguồn đã chọn không hợp lệ.', 'Selected source intervals are invalid.'),
    'missing_reference_intervals': ('Thiếu các đoạn tham chiếu chung.', 'Shared reference intervals are missing.'),
    'invalid_reference': ('Các đoạn tham chiếu không hợp lệ.', 'Reference intervals are invalid.'),
    'missing_reference_text': ('Thiếu văn bản tham chiếu chung.', 'Shared reference text is missing.'),
    'missing_transcript': ('Thiếu transcript nguồn dùng để đối chiếu.', 'The source transcript is missing.'),
    'unknown_transcript_language': ('Chưa xác định được ngôn ngữ transcript.', 'The transcript language could not be determined.'),
    'different_transcript_language': ('Transcript và tham chiếu khác ngôn ngữ.', 'The transcript and reference have different languages.'),
    'missing_selected_transcript': ('Không có lời nhận dạng được trong các đoạn đã chọn.', 'No recognized speech overlaps the selected intervals.'),
}


def score_percent(value):
    return f'{value:.2%}' if value is not None else None


def file_exists(path):
    try:
        return bool(path and Path(path).is_file() and Path(path).stat().st_size)
    except OSError:
        return False


def source_error(source):
    if not source['path'] and source['source'] == 'youtube':
        return 'not_downloaded'
    if not file_exists(source['path']):
        return 'missing'
    return None


def check_source(source):
    error = source_error(source)
    if error:
        return None, error
    try:
        return probe(source['path'])['duration'], None
    except (FileNotFoundError, TimeoutExpired):
        return None, 'probe_unavailable'
    except ValueError as exc:
        return None, 'too_long' if str(exc) == 'video_too_long' else 'unreadable'
    except (OSError, RuntimeError, KeyError):
        return None, 'unreadable'


def reference_clock(value):
    match = re.fullmatch(r'([0-9]{1,4}):([0-5][0-9](?:\.[0-9]{1,6})?)', value.strip())
    if not match:
        raise ValueError()
    return int(match[1]) * 60 + float(match[2])


def normalize_reference(intervals, text, duration):
    if not isinstance(intervals, list) or len(intervals) > 100 or len(text) > 10000:
        raise ValueError()
    interval_metrics([], intervals, duration)
    merged = []
    for start, end in sorted((float(a), float(b)) for a, b in intervals):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return {'intervals': merged, 'text': text.strip()}


def report_for(job):
    if job['state'] == 'done' and job['report']:
        try:
            data = json.loads(Path(job['report']).read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def batch_reference(jobs):
    for job in jobs:
        if job['reference'] is not None:
            return job['reference']
    for job in jobs:
        metrics = report_for(job).get('metrics') or {}
        if 'reference_intervals' in metrics or 'reference_text' in metrics:
            return {'intervals': metrics.get('reference_intervals') or [], 'text': metrics.get('reference_text') or '',
                    'provenance': metrics.get('reference_provenance') or metrics.get('reference_source')}
    return EMPTY_REFERENCE


def report_metrics(data, reference):
    if not data:
        return {}
    metrics = {}
    if data.get('selected') and reference['intervals']:
        try:
            metrics['temporal'] = evaluate_report(data, {**reference, 'text': ''})['temporal']
        except (KeyError, TypeError, ValueError):
            pass
    if (reference.get('language') in ('vi', 'en') and data.get('transcript_language') == reference['language']
            and isinstance(data.get('text_summary'), str)):
        f1 = rouge_f1(data['text_summary'], reference['text'])
        if f1 is not None:
            metrics['rouge1'] = {'f1': f1}
    return metrics


def measured(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def reference_snapshot(row):
    return {**row['content'], 'version': row['id'], 'provenance': row['provenance'], 'checked': row['checked'],
            'language': row['language'], 'generator': row['generator'], 'parent_id': row['parent_id'],
            'checked_at': row['checked_at'].isoformat() if row['checked_at'] else None}


def latest_reference(db, digest, seconds, *, language='vi', checked=False):
    if not digest:
        return None
    sql = """SELECT * FROM experiment_references WHERE source_digest=%s AND target_seconds=%s AND language=%s"""
    if checked:
        sql += ' AND checked'
    return db(sql + ' ORDER BY id DESC LIMIT 1', (digest, seconds, language))


def register_experiments(app, admin, target, t, thumbnail, status, job_error, localtime):
    def mode_name(mode):
        return t(*EXPERIMENT_NAMES.get(mode, (mode, mode)))

    preview_lock = Lock()

    def source(ident):
        row = query('SELECT v.*,u.username ' + SOURCE_FROM + ' AND v.id=%s', (ident,), True)
        if not row:
            abort(404)
        return row

    def group_jobs(batch):
        jobs = query('SELECT j.*,v.title,v.duration,v.owner,u.username ' + BATCH_FROM
                     + ' AND j.batch_id=%s ORDER BY j.queue_order', (batch,))
        if not jobs:
            abort(404)
        return sorted(jobs, key=lambda j: MODES.index(j['mode']) if j['mode'] in MODES else len(MODES))

    def evaluation(batch):
        sql = 'SELECT * FROM experiment_evaluations WHERE batch_id=%s'
        task = query(sql, (batch,), True)
        cutoff = now() - timedelta(seconds=EVALUATION_TIMEOUT_SECONDS + 30)
        if task and task['state'] in ACTIVE[1:] and task['updated'] < cutoff:
            # Recover an orphaned worker even when the scheduler is unavailable.
            with connect() as c:
                c.execute("""UPDATE experiment_evaluations
                    SET state='failed',error='evaluation_timeout',revision=revision+1,updated=%s
                    WHERE batch_id=%s AND revision=%s AND state=ANY(%s) AND updated<%s""",
                    (now(), batch, task['revision'], list(ACTIVE[1:]), cutoff))
                return c.execute(sql, (batch,)).fetchone()
        return task

    def evaluated_reference(jobs, task):
        ident = (task or {}).get('reference_id') or (jobs[0].get('experiment_reference_id') if jobs else None)
        if ident:
            row = query('SELECT * FROM experiment_references WHERE id=%s', (ident,), True)
            if row:
                return reference_snapshot(row)
        return batch_reference(jobs)

    def evaluation_info(task):
        if not task:
            return {'state': 'idle', 'active': False, 'label': ''}
        state = task['state']
        labels = {
            'queued': ('Chờ kết quả thực nghiệm và đến lượt đánh giá', 'Waiting for experiment results and an evaluation slot'),
            'preparing': ('Đang chuẩn bị tham chiếu', 'Preparing reference'),
            'generating': ('Đang tạo tham chiếu AI', 'Generating AI reference'),
            'scoring': ('Đang tính điểm', 'Scoring results'),
            'done': ('Đánh giá hoàn thành', 'Evaluation complete'),
            'failed': ('Đánh giá chưa hoàn thành', 'Evaluation incomplete'),
        }
        errors = {
            'analysis_incomplete': ('Dữ liệu phân tích chưa bao phủ nguồn.', 'Source analysis did not cover the timeline.'),
            'invalid_reference': ('AI trả về tham chiếu không hợp lệ.', 'AI returned an invalid reference.'),
            'invalid_budget': ('Các đoạn AI chọn không khớp ngân sách thời lượng.', 'The AI intervals did not match the duration budget.'),
            'invalid_response': ('Không đọc được phản hồi AI.', 'The AI response could not be read.'),
            'provider_timeout': ('AI cục bộ không phản hồi trong thời hạn.', 'Local AI did not respond before the timeout.'),
            'provider_unavailable': ('Không kết nối được AI cục bộ hoặc yêu cầu quá hạn.', 'Local AI was unavailable or timed out.'),
            'gemini_quota': ('Đã chạm hạn mức Gemini.', 'Gemini quota was reached.'),
            'gemini_network': ('Lỗi kết nối Gemini.', 'Gemini connection failed.'),
            'gemini_missing_key': ('Thiếu cấu hình khóa Gemini.', 'Gemini API key is missing.'),
            'input_too_large': ('Dữ liệu nguồn vượt giới hạn đầu vào đánh giá.', 'Source evidence exceeds the evaluation input limit.'),
            'source_unavailable': ('Tệp nguồn không còn sẵn.', 'The source file is unavailable.'),
            'source_changed': RUN_ERRORS['experiment_source_changed'],
            'no_results': ('Chưa có phương pháp nào tạo kết quả thành công.', 'No method produced a successful result.'),
            'insufficient_results': ('Kết quả chưa có dữ liệu phù hợp để chấm.', 'Results lack comparable scoring data.'),
            'evaluation_timeout': ('Tác vụ vượt giới hạn thời gian.', 'The evaluation timed out.'),
            'interrupted': ('Tác vụ bị gián đoạn khi máy chủ dừng.', 'The evaluation was interrupted by a server stop.'),
        }
        error = task['error']
        label = labels[state]
        if state == 'done' and any(row.get('issues') for row in (task['scores'] or {}).values()):
            label = ('Đã tính các điểm có đủ dữ liệu', 'Scores calculated where data was available')
        return dict(state=state, active=state in ACTIVE, label=t(*label), language=task['language'], revision=task['revision'],
                    error_code=error,
                    reason=t(*errors[error]) if error in errors else job_error(error) if error else None,
                    reference_seconds=task['reference_seconds'], scoring_seconds=task['scoring_seconds'])

    def metrics_for(job, data, reference, task):
        if task:
            return (task['scores'] or {}).get(job['id'], {})
        return report_metrics(data, reference)

    def summaries(jobs, reference, task):
        positions = {}
        queue_message = None
        if any(job['state'] == 'queued' for job in jobs):
            queue = query("""WITH ranked AS (
                SELECT j.id, row_number() OVER (ORDER BY j.created,j.queue_order) AS position
                FROM jobs j JOIN videos v ON v.id=j.video_id JOIN users u ON u.id=v.owner
                WHERE j.state='queued' AND j.cancel=0 AND j.deleted=0 AND v.deleted=0
                      AND (u.active=1 OR j.batch_id IS NOT NULL)
                ), busy AS (
                    SELECT id,mode,batch_id FROM jobs WHERE state='running' ORDER BY started LIMIT 1
                )
                SELECT ranked.*,busy.id AS active_id,busy.mode AS active_mode,busy.batch_id AS active_batch
                FROM ranked LEFT JOIN busy ON true WHERE ranked.id=ANY(%s)""",
                ([job['id'] for job in jobs if job['state'] == 'queued'],))
            positions = {item['id']: item['position'] for item in queue}
            health = app.extensions.get('queue_health', {})
            if health.get('retrying'):
                queue_message = t('Hàng đợi tạm lỗi và đang thử lại.', 'The queue hit an error and is retrying.')
            elif time.monotonic() - health.get('heartbeat', -float('inf')) > 20:
                queue_message = t('Bộ xử lý nền chưa phản hồi.', 'The background scheduler has not responded.')
            elif queue and queue[0]['active_id']:
                busy = queue[0]
                name = mode_name(busy['active_mode']) if busy['active_batch'] else t('Video khác', 'Another video')
                queue_message = t('Đang xử lý {} ({})', 'Processing {} ({})').format(name, busy['active_id'][:8])
        rows = []
        for job in jobs:
            data = report_for(job)
            metrics = metrics_for(job, data, reference, task)
            state = job['state']
            error = job['error']
            localized_error = t(*RUN_ERRORS[error]) if error in RUN_ERRORS else job_error(error) if error else None
            position = positions.get(job['id'])
            queue_status = t('Vị trí hàng đợi {}', 'Queue position {}').format(position) if position else None
            if state == 'queued' and queue_message:
                queue_status = ' · '.join(filter(None, (queue_status, queue_message)))
            issues = dict(metrics.get('issues', {}))
            if state == 'done':
                if not metrics.get('temporal') and not reference['intervals']:
                    issues.setdefault('temporal', 'missing_reference_intervals')
                if not metrics.get('rouge1') and not reference['text']:
                    issues.setdefault('rouge1', 'missing_reference_text')
            rows.append(dict(
                id=job['id'], mode=job['mode'], name=mode_name(job['mode']), state=state,
                status=t('Không áp dụng', 'Not applicable') if state == 'not_applicable' else status(state), stage=status(job['stage']), progress=job['progress'],
                error=localized_error, queue_position=position, queue_status=queue_status,
                elapsed=measured(job['elapsed']) if state == 'done' else None,
                output_duration=measured(data.get('output_duration')),
                output=url_for('experiment_output', ident=job['id']) if state == 'done' and file_exists(job['output']) else None,
                retry=url_for('experiment_retry', ident=job['id']) if state in ('failed', 'cancelled') else None,
                temporal=metrics.get('temporal'), rouge1=(metrics.get('rouge1') or {}).get('f1'),
                score_issues={key: t(*SCORE_ISSUES[code]) for key, code in issues.items()},
            ))
        return rows

    def source_list():
        term = request.args.get('q', '').replace(chr(0), '').strip()[:100]
        page = max(1, min(request.args.get('page', 1, type=int), 1000000))
        pattern = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        videos = query('SELECT v.*,u.username ' + SOURCE_FROM
                       + ' AND (v.title ILIKE %s OR u.username ILIKE %s OR u.display_name ILIKE %s)'
                       ' ORDER BY v.created DESC,v.id LIMIT 13 OFFSET %s', (pattern, pattern, pattern, (page-1)*12))
        for row in videos:
            error = source_error(row)
            row['reason'] = t(*SOURCE_ERRORS[error]) if error else None
        return videos[:12], term, page, len(videos) > 12

    def render(batch=None, edit=None, error=None):
        videos, term, page, more = source_list()
        groups = query('SELECT j.batch_id,v.title,u.username,MIN(j.created) AS created ' + BATCH_FROM
                       + ' GROUP BY j.batch_id,v.title,u.username ORDER BY created DESC,j.batch_id DESC')
        batch = batch or (groups[0]['batch_id'] if groups else None)
        jobs = group_jobs(batch) if batch else []
        group = jobs[0] if jobs else None
        task = evaluation(batch) if batch else None
        reference = evaluated_reference(jobs, task)
        language = task['language'] if task else session.get('lang','vi')
        group_source = source(group['video_id']) if group else None
        digest = group.get('experiment_source_digest') if group else None
        if group and not digest and request.args.get('quality') == '1' and file_exists(group_source['path']):
            try:
                digest = source_digest(group_source['path'])
            except OSError:
                pass
        latest = latest_reference(lambda sql, params: query(sql, params, True), digest, group['target'], language=language) if group else None
        draft = latest if latest and not latest['checked'] and latest['provenance'] != 'ai' else None
        editor = draft['content'] if draft else reference
        pairs = edit[0] if edit is not None else [(clock(a), clock(b)) for a, b in editor['intervals']]
        return render_template('experiments.html', videos=videos, term=term, page=page, more=more, groups=groups,
                               batch=batch, group=group, rows=summaries(jobs, reference, task), evaluation=evaluation_info(task),
                               source_ready=bool(group_source and file_exists(group_source['path'])),
                               reference=reference, draft=draft, pairs=pairs, reference_text=edit[1] if edit is not None else editor['text'],
                               experiment_mode_name=mode_name,
                               reference_error=error, submission=uuid.uuid4().hex)

    def checked_source(ident):
        row = source(ident)
        duration, error = check_source(row)
        if error:
            abort(400, description=t(*SOURCE_ERRORS[error]))
        return row, duration

    def lock_source(c, row):
        eligible = c.execute('SELECT path FROM videos WHERE id=%s AND deleted=0 FOR SHARE',
                             (row['id'],)).fetchone()
        if not eligible or eligible['path'] != row['path']:
            abort(409)

    def reserve(c, needed):
        active = c.execute("""SELECT count(*) n FROM jobs WHERE batch_id IS NOT NULL AND deleted=0
                             AND cancel=0 AND state IN ('queued','running')""").fetchone()['n']
        if active + needed > 12:
            abort(429)

    @app.route('/experiments', methods=['GET', 'POST'])
    @admin
    def experiments():
        if request.method == 'GET':
            return render(request.args.get('batch'))
        batch = request.form.get('submission', uuid.uuid4().hex)
        if not re.fullmatch(r'[0-9a-f]{32}', batch):
            abort(400)
        row, duration = checked_source(request.form.get('video_id', ''))
        seconds = target(duration)
        try:
            digest = source_digest(row['path'])
            window = segment_window()
        except OSError:
            abort(400, description=t(*SOURCE_ERRORS['missing']))
        except ValueError:
            abort(400, description=t('Cấu hình phân đoạn phải từ 1 đến 30 giây.', 'The segment window must be 1 to 30 seconds.'))
        with connect() as c:
            c.execute('SELECT pg_advisory_xact_lock(76291343)')
            if c.execute('SELECT 1 FROM jobs WHERE batch_id=%s LIMIT 1', (batch,)).fetchone():
                return redirect(url_for('experiments', batch=batch) + '#experiment-results')
            lock_source(c, row)
            reserve(c, len(MODES))
            language = session.get('lang','vi')
            version = latest_reference(lambda sql, params: c.execute(sql, params).fetchone(),
                                       digest, seconds, language=language, checked=True)
            snapshot = Jsonb(reference_snapshot(version)) if version else None
            created = now()
            for mode in MODES:
                c.execute("""INSERT INTO jobs(id,video_id,mode,target,created,batch_id,reference,
                             experiment_reference_id,experiment_source_digest,experiment_segment_seconds)
                             VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                          (uuid.uuid4().hex, row['id'], mode, seconds, created, batch, snapshot,
                           version['id'] if version else None, digest, window))
            enqueue(c, batch, language)
        audit(g.user['id'], 'experiment', batch)
        return redirect(url_for('experiments', batch=batch) + '#experiment-results')

    @app.get('/experiments/sources/<ident>')
    @admin
    def experiment_source(ident):
        row = source(ident)
        duration, error = check_source(row)
        if error:
            return jsonify(reason=t(*SOURCE_ERRORS[error]))
        return jsonify(duration=duration, duration_label=clock(duration), title=row['title'],
                       owner=row['username'], uploaded=localtime(row['created']),
                       thumbnail=url_for('experiment_thumbnail', ident=ident),
                       preview=url_for('experiment_preview', ident=ident),
                       compatible_preview=url_for('experiment_preview', ident=ident, compatible=1))

    @app.get('/experiments/sources/<ident>/thumbnail')
    @admin
    def experiment_thumbnail(ident):
        return thumbnail(source(ident))

    @app.get('/experiments/sources/<ident>/preview')
    @admin
    def experiment_preview(ident):
        row = source(ident)
        if not file_exists(row['path']):
            abort(404)
        path = Path(row['path'])
        if request.args.get('compatible') == '1':
            try:
                stat = path.stat()
                folder = DATA / 'experiment-previews'
                # A versioned derivative keeps the original untouched and supports seeking.
                name = uuid.uuid5(uuid.NAMESPACE_URL, f'{path}:{stat.st_mtime_ns}:{stat.st_size}').hex
                converted = folder / f'{name}.mp4'
                with preview_lock:
                    if not converted.is_file():
                        folder.mkdir(parents=True, exist_ok=True)
                        with TemporaryDirectory(dir=folder) as work:
                            temporary = Path(work) / 'preview.mp4'
                            run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '2', '-i', str(path),
                                 '-map', '0:v:0', '-map', '0:a:0?', '-filter_threads', '1',
                                 '-vf', r'scale=-2:trunc(min(ih\,480)/2)*2',
                                 '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2',
                                 '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-movflags', '+faststart',
                                 str(temporary)], timeout=180)
                            temporary.replace(converted)
                path = converted
            except (OSError, RuntimeError, TimeoutExpired):
                abort(400, description=t('Không tạo được bản xem trước tương thích.', 'Could not create a compatible preview.'))
        return send_file(path, conditional=True)

    @app.get('/experiments/groups/<batch>/status')
    @admin
    def experiment_status(batch):
        jobs = group_jobs(batch)
        task = evaluation(batch)
        reference = evaluated_reference(jobs, task)
        return jsonify(rows=summaries(jobs, reference, task), evaluation=evaluation_info(task), reference=reference)

    @app.post('/experiments/groups/<batch>/evaluation')
    @admin
    def experiment_evaluate(batch):
        group_jobs(batch)
        with connect() as c:
            c.execute('SELECT pg_advisory_xact_lock(76291343)')
            task = c.execute('SELECT * FROM experiment_evaluations WHERE batch_id=%s FOR UPDATE', (batch,)).fetchone()
            requested = request.form.get('revision', type=int)
            if not task or task['state']=='failed' and requested == task['revision']:
                enqueue(c, batch, task['language'] if task else session.get('lang','vi'), replace=bool(task))
        return redirect(url_for('experiments', batch=batch) + '#experiment-charts')

    @app.get('/experiments/results/<ident>')
    @admin
    def experiment_output(ident):
        row = query('SELECT j.output ' + BATCH_FROM + " AND j.id=%s AND j.state='done'", (ident,), True)
        if not row or not file_exists(row['output']):
            abort(404)
        return send_file(row['output'], mimetype='video/mp4', conditional=True)

    @app.post('/experiments/results/<ident>/retry')
    @admin
    def experiment_retry(ident):
        job = query('SELECT j.* ' + BATCH_FROM + ' AND j.id=%s', (ident,), True)
        if not job:
            abort(404)
        if job['state'] not in ('failed', 'cancelled'):
            abort(409)
        row, duration = checked_source(job['video_id'])
        if job['target'] >= duration:
            abort(400, description=t('Thời lượng yêu cầu phải ngắn hơn video nguồn.', 'The requested duration must be shorter than the source.'))
        with connect() as c:
            c.execute('SELECT pg_advisory_xact_lock(76291343)')
            task = c.execute('SELECT * FROM experiment_evaluations WHERE batch_id=%s FOR UPDATE', (job['batch_id'],)).fetchone()
            if task and task['state'] != 'queued':
                enqueue(c, job['batch_id'], task['language'], replace=True)
            lock_source(c, row)
            current = c.execute('SELECT state,deleted FROM jobs WHERE id=%s FOR UPDATE', (ident,)).fetchone()
            if not current or current['deleted'] or current['state'] not in ('failed', 'cancelled'):
                abort(409)
            reserve(c, 1)
            c.execute("""UPDATE jobs SET state='queued',stage='queued',progress=0,cancel=0,started=NULL,
                         finished=NULL,error=NULL,elapsed=NULL,output=NULL,report=NULL WHERE id=%s""", (ident,))
        audit(g.user['id'], 'experiment_retry', ident)
        return redirect(url_for('experiments', batch=job['batch_id']) + '#experiment-results')

    @app.post('/experiments/groups/<batch>/reference')
    @admin
    def experiment_reference(batch):
        jobs = group_jobs(batch)
        starts, ends = request.form.getlist('start'), request.form.getlist('end')
        text = request.form.get('reference_text', '')
        pairs = list(zip(starts, ends))
        from local_ai import matches_output_language
        checked = request.form.get('action') == 'check'
        previous_task = evaluation(batch)
        language = previous_task['language'] if previous_task else session.get('lang','vi')
        group = jobs[0]
        row, duration = checked_source(group['video_id'])
        try:
            if len(starts) != len(ends) or len(pairs) > 100:
                raise ValueError()
            intervals = [[reference_clock(a), reference_clock(b)] for a, b in pairs if a.strip() or b.strip()]
            reference = normalize_reference(intervals, text, duration)
            if checked and (not any(reference.values()) or reference['text'] and not matches_output_language(reference['text'], language)):
                raise ValueError()
            digest = source_digest(row['path'])
        except (ValueError, TypeError, OSError):
            message = t('Nhập tham chiếu hợp lệ. Mốc phút:giây phải nằm trong video và bắt đầu trước kết thúc. Cần ít nhất một khoảng hoặc văn bản đúng ngôn ngữ đánh giá để xác nhận.',
                        'Enter a valid reference. Minutes:seconds ranges must be within the source with start before end. Add a range or text in the evaluation language before confirming.')
            return render(batch, (pairs[:100], text[:10000]), message), 400
        if group.get('experiment_source_digest') and group['experiment_source_digest'] != digest:
            abort(400, description=t(*RUN_ERRORS['experiment_source_changed']))
        with connect() as c:
            c.execute('SELECT pg_advisory_xact_lock(76291343)')
            lock_source(c, row)
            task = c.execute('SELECT * FROM experiment_evaluations WHERE batch_id=%s FOR UPDATE', (batch,)).fetchone()
            language = task['language'] if task else session.get('lang','vi')
            current = c.execute("SELECT reference FROM jobs WHERE batch_id=%s AND deleted=0 ORDER BY queue_order LIMIT 1", (batch,)).fetchone()
            parent = (current or {}).get('reference') or {}
            generator = parent.get('generator')
            if generator:
                reference['overview'] = parent.get('overview', '')
                reference['details'] = [part for part in parent.get('details', [])
                                        if [part['start'],part['end']] in reference['intervals']]
            version = c.execute("""INSERT INTO experiment_references
                                (source_digest,target_seconds,content,provenance,checked,created,reviewer,language,generator,parent_id,checked_at)
                                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                                (digest, group['target'], Jsonb(reference), 'ai_assisted' if generator else 'human',
                                 checked, now(), g.user['id'] if checked else None, language,
                                 Jsonb(generator) if generator else None, parent.get('version'), now() if checked else None)).fetchone()
            if checked:
                enqueue(c, batch, language, replace=True)
                c.execute('SELECT id FROM jobs WHERE batch_id=%s ORDER BY queue_order FOR UPDATE', (batch,)).fetchall()
                c.execute("""UPDATE jobs SET reference=%s,experiment_reference_id=%s
                             WHERE batch_id=%s AND deleted=0""",
                          (Jsonb(reference_snapshot(version)), version['id'], batch))
        audit(g.user['id'], 'experiment_reference' if checked else 'experiment_reference_draft', batch)
        flash(t('Đã xác nhận tham chiếu và xếp hàng tính lại điểm.', 'Reference confirmed and rescoring queued.') if checked else
              t('Đã lưu nháp tham chiếu.', 'Reference draft saved.'))
        return redirect(url_for('experiments', batch=batch, quality=1) + '#experiment-quality')

    @app.get('/experiments/export')
    @admin
    def export():
        batch = request.args.get('batch')
        jobs = group_jobs(batch) if batch else query('SELECT j.* ' + BATCH_FROM + ' ORDER BY j.created,j.queue_order')
        by_group = {}
        for job in jobs:
            by_group.setdefault(job['batch_id'], []).append(job)
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(['job_id','batch_id','mode','state','target_seconds','elapsed_seconds','output_seconds',
                         'completion','configuration','reference','precision','recall','f1','rouge1_f1',
                         'method_name','state_label','reference_version','reference_source','source_sha256','segment_seconds',
                         'evaluation_state','reference_verification','evaluation_language','reference_preparation_seconds','scoring_seconds'])
        for peers in by_group.values():
            task = evaluation(peers[0]['batch_id'])
            reference = evaluated_reference(peers, task)
            for job in peers:
                data = report_for(job)
                metrics = metrics_for(job, data, reference, task)
                temporal = metrics.get('temporal') or {}
                config = {key: data.get(key) for key in ('algorithm','segment_seconds','whisper_model','runtime','warnings','target_seconds')}
                writer.writerow([job['id'],job['batch_id'],job['mode'],job['state'],job['target'],
                                 measured(job['elapsed']) if job['state'] == 'done' else None,
                                 measured(data.get('output_duration')),data.get('completion'),json.dumps(config,ensure_ascii=False),
                                 json.dumps(reference,ensure_ascii=False),score_percent(temporal.get('precision')),
                                 score_percent(temporal.get('recall')),score_percent(temporal.get('f1')),
                                 score_percent((metrics.get('rouge1') or {}).get('f1')),
                                 mode_name(job['mode']),
                                 t('Không áp dụng','Not applicable') if job['state']=='not_applicable' else status(job['state']),
                                 reference.get('version'),
                                 reference.get('provenance') or ('legacy_unverified' if reference['intervals'] or reference['text'] else None),
                                 job['experiment_source_digest'],job['experiment_segment_seconds'] or data.get('segment_seconds'),
                                 task['state'] if task else None,
                                 'human_checked' if reference.get('checked') else 'ai_unverified' if reference.get('provenance') == 'ai'
                                 else 'legacy_unverified' if reference['intervals'] or reference['text'] else None,
                                 task['language'] if task else reference.get('language'),
                                 task['reference_seconds'] if task else None,task['scoring_seconds'] if task else None])
        return send_file(io.BytesIO(stream.getvalue().encode('utf-8-sig')), as_attachment=True,
                         download_name=f'experiments-{batch}.csv' if batch else 'experiments.csv', mimetype='text/csv')
