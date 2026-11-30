"""Owner-scoped features for the personal workspace."""
import difflib
import json
import re
import shutil
import uuid
from pathlib import Path

from werkzeug.datastructures import MultiDict

from flask import abort, g, jsonify, redirect, render_template, request, url_for
from psycopg.types.json import Jsonb

from db import DATA, connect, execute, now, query

VISIBLE = """FROM jobs j JOIN videos v ON v.id=j.video_id
             WHERE v.owner=%s AND v.deleted=0 AND j.deleted=0 AND j.batch_id IS NULL"""
NOTICES = """FROM job_notifications n JOIN jobs j ON j.id=n.job_id
             JOIN videos v ON v.id=j.video_id
             WHERE v.owner=%s AND v.deleted=0 AND j.deleted=0 AND j.batch_id IS NULL"""
DEFAULT_SUBTITLES = dict(burn=False, size='medium', color='white', background='outline', position='bottom')
CATEGORIES = {
    'accuracy': ('Sai nội dung', 'Incorrect content'),
    'omission': ('Thiếu ý quan trọng', 'Missing key point'),
    'scene': ('Cảnh không khớp lời kể', 'Scene mismatch'),
    'voice': ('Giọng đọc khó nghe', 'Unclear narration'),
    'subtitle': ('Phụ đề sai hoặc lệch', 'Incorrect or mistimed subtitles'),
    'other': ('Ý kiến khác', 'Other'),
}


def unread(owner):
    return query('SELECT count(*) n ' + NOTICES + ' AND n.read_at IS NULL', (owner,), True)['n']


def parse_draft(form, report):
    scripts = form.getlist('scripts')
    sources = form.getlist('sources')
    overview = form.get('overview', '')
    if (len(scripts) != len(report['draft_story']) or len(sources) != len(scripts)
            or len(overview) > 2000 or any(len(s) > 4000 for s in scripts)
            or any(len(s) > 80 for s in sources)):
        raise ValueError()
    ranges = []
    for index in range(len(scripts)):
        value = form.get(f'ranges_{index}', '').strip()
        intervals = []
        for line in value.splitlines():
            start, end = map(float, line.split(','))
            if not 0 <= start < end <= report['source_duration'] or end - start < .04 - 1e-8:
                raise ValueError()
            intervals.append([start, end])
        if len(intervals) > 8:
            raise ValueError()
        ranges.append(intervals)
    subtitles = {
        'burn': form.get('burn') == '1',
        'size': form.get('size', 'medium'),
        'color': form.get('color', 'white'),
        'background': form.get('background', 'outline'),
        'position': form.get('position', 'bottom'),
    }
    if (subtitles['size'] not in ('small', 'medium', 'large')
            or subtitles['color'] not in ('white', 'yellow')
            or subtitles['background'] not in ('outline', 'box')
            or subtitles['position'] not in ('top', 'bottom')):
        raise ValueError()
    return dict(overview=overview, scripts=scripts, sources=sources, ranges=ranges, subtitles=subtitles)


def library_data(owner, args, *, facets=True):
    term = args.get('q', '')[:100]
    page = max(1, min(args.get('page', 1, type=int), 1000000))
    params = [owner, '%' + term + '%']
    where = ['v.owner=%s', 'v.deleted=0', 'v.title ILIKE %s']
    for field, clause, value in (
        ('folder', 'v.folder_id=%s', args.get('folder', type=int)),
        ('tag', '%s=ANY(v.tags)', args.get('tag', '')[:50]),
        ('lang', 'recent.language=%s', args.get('lang') if args.get('lang') in ('vi', 'en') else None),
        ('state', 'recent.state=%s', args.get('state', '')[:30]),
    ):
        if value:
            where.append(clause)
            params.append(value)
    for key, comparator in [('from', '>='), ('to', '<')]:
        try:
            from datetime import date
            day = date.fromisoformat(args.get(key, ''))
        except ValueError:
            continue
        where.append(f"v.created {comparator} (%s::date {'+ 1' if key == 'to' else ''})::timestamp AT TIME ZONE 'Asia/Bangkok'")
        params.append(day)
    if args.get('favorite') == '1':
        where.append('v.favorite')
    order = {'old': 'v.created ASC', 'title': 'lower(v.title)', 'duration': 'v.duration DESC NULLS LAST'}
    order = order.get(args.get('sort'), 'v.created DESC')
    rows = query(f"""SELECT v.*, recent.state, recent.stage, recent.language, recent.id latest_job,
        (SELECT count(*) FROM jobs WHERE video_id=v.id AND deleted=0 AND batch_id IS NULL) runs
        FROM videos v LEFT JOIN LATERAL (
           SELECT id, state, stage, COALESCE(output_language,CASE WHEN mode IN ('review_en','ai_en') THEN 'en'
               WHEN mode IN ('review','ai') THEN 'vi' END) language FROM jobs
           WHERE video_id=v.id AND deleted=0 AND batch_id IS NULL ORDER BY created DESC,id DESC LIMIT 1
        ) recent ON true WHERE {' AND '.join(where)}
        ORDER BY {order},v.id LIMIT 13 OFFSET %s""", (*params, (page - 1)*12))
    if not facets:
        return dict(videos=rows[:12])
    folders = query('SELECT * FROM video_folders WHERE owner=%s ORDER BY name', (owner,))
    tags = query('SELECT DISTINCT unnest(tags) tag FROM videos WHERE owner=%s AND deleted=0 ORDER BY tag', (owner,))
    return dict(videos=rows[:12], term=term, page=page, more=len(rows)>12, folders=folders, tags=tags)


def register(app, login, video, job, capacity):
    @app.get('/dashboard')
    @login
    def dashboard():
        owner = g.user['id']
        totals = query("""SELECT count(*) FILTER (WHERE j.state='done') done,
            count(*) FILTER (WHERE j.state IN ('queued','running')) active,
            count(*) FILTER (WHERE j.state='awaiting_review') review """ + VISIBLE, (owner,), True)
        totals['videos'] = query('SELECT count(*) n FROM videos WHERE owner=%s AND deleted=0', (owner,), True)['n']
        recent = library_data(owner, MultiDict(), facets=False)['videos'][:6]
        actions = query("""SELECT j.id,j.state,j.draft_saved_at,v.title """ + VISIBLE +
                        " AND j.state IN ('failed','awaiting_review') ORDER BY j.created DESC LIMIT 12", (owner,))
        return render_template('dashboard.html', totals=totals, recent=recent, actions=actions)

    @app.get('/notifications')
    @login
    def notifications():
        page = max(1, min(request.args.get('page', 1, type=int), 1000000))
        items = query('SELECT n.*,v.title ' + NOTICES +
                      ' ORDER BY n.created DESC,n.job_id,n.state LIMIT 26 OFFSET %s', (g.user['id'], (page-1)*25))
        return render_template('notifications.html', items=items[:25], page=page, more=len(items)>25)

    @app.post('/notifications/read')
    @login
    def read_notifications():
        ident = request.form.get('job')
        where = ''
        params = [g.user['id']]
        if ident:
            job(ident)
            where = ' AND n.job_id=%s AND n.state=%s'
            params.extend((ident, request.form.get('state')))
        execute('UPDATE job_notifications SET read_at=now() WHERE (job_id,state) IN '
                '(SELECT n.job_id,n.state ' + NOTICES + ' AND n.read_at IS NULL' + where + ')', params)
        if ident and request.form.get('open'):
            return redirect(url_for('result', ident=ident))
        return redirect(url_for('notifications'))

    @app.post('/jobs/<ident>/draft')
    @login
    def save_draft(ident):
        j = job(ident)
        if j['mode'] != 'review_story' or j['state'] != 'awaiting_review' or not j['report']:
            return jsonify(error='conflict'), 409
        report = json.loads(Path(j['report']).read_text(encoding='utf-8'))
        if not report.get('draft_story'):
            return jsonify(error='conflict'), 409
        try:
            draft = parse_draft(request.form, report)
            revision = int(request.form['revision'])
        except (ValueError, KeyError, OverflowError):
            return jsonify(error='invalid'), 400
        timestamp = now()
        with connect() as c:
            row = c.execute("""UPDATE jobs SET draft=%s,draft_revision=draft_revision+1,draft_saved_at=%s
                WHERE id=%s AND draft_revision=%s AND state='awaiting_review' AND deleted=0 AND cancel=0
                RETURNING draft_revision""", (Jsonb(draft),timestamp,ident,revision)).fetchone()
        if not row:
            return jsonify(error='conflict'), 409
        return jsonify(revision=row['draft_revision'], saved_at=timestamp.isoformat())

    @app.post('/videos/<ident>/metadata')
    @login
    def video_metadata(ident):
        video(ident)
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        tags = list(dict.fromkeys(t.strip().casefold() for t in request.form.get('tags', '').split(',') if t.strip()))
        folder = request.form.get('folder', type=int)
        owner = g.user['id']
        if not title or len(title)>200 or len(description)>2000 or len(tags)>20 or any(len(t)>50 for t in tags):
            abort(400)
        with connect() as c:
            if folder is not None and not c.execute(
                'SELECT id FROM video_folders WHERE id=%s AND owner=%s FOR UPDATE', (folder,owner)).fetchone():
                abort(404)
            c.execute('UPDATE videos SET title=%s,description=%s,favorite=%s,tags=%s,folder_id=%s WHERE id=%s AND deleted=0',
                      (title,description,request.form.get('favorite')=='1',tags,folder,ident))
        return redirect(url_for('video_detail', ident=ident))

    @app.post('/folders')
    @login
    def edit_folder():
        owner = g.user['id']
        ident = request.form.get('id', type=int)
        action = request.form.get('action')
        name = request.form.get('name', '').strip()
        if action != 'delete' and not 1 <= len(name) <= 100:
            abort(400)
        from psycopg import IntegrityError
        try:
            with connect() as c:
                if ident is not None and not c.execute('SELECT id FROM video_folders WHERE id=%s AND owner=%s FOR UPDATE',
                                                       (ident,owner)).fetchone():
                    abort(404)
                if action=='delete' and ident is not None:
                    c.execute('UPDATE videos SET folder_id=NULL WHERE folder_id=%s AND owner=%s',(ident,owner))
                    c.execute('DELETE FROM video_folders WHERE id=%s AND owner=%s',(ident,owner))
                elif action=='rename' and ident is not None:
                    c.execute('UPDATE video_folders SET name=%s WHERE id=%s AND owner=%s',(name,ident,owner))
                elif action=='create' and ident is None:
                    c.execute('INSERT INTO video_folders(owner,name) VALUES(%s,%s)',(owner,name))
                else:
                    abort(400)
        except IntegrityError:
            abort(409)
        return redirect(url_for('library'))

    @app.post('/jobs/<ident>/feedback')
    @login
    def feedback(ident):
        j = job(ident)
        v = video(j['video_id'])
        fid = request.form.get('feedback', type=int)
        if request.form.get('feedback') and fid is None:
            abort(400)
        if request.form.get('action')=='delete' and fid is not None:
            execute('DELETE FROM version_feedback WHERE id=%s AND job_id=%s',(fid,ident))
        else:
            category = request.form.get('category')
            comment = request.form.get('comment','').strip()
            paragraph = request.form.get('paragraph', type=int)
            seconds = request.form.get('seconds', type=float)
            if (category not in CATEGORIES or len(comment)>2000 or
                (request.form.get('paragraph') and paragraph is None) or
                (request.form.get('seconds') and seconds is None) or
                (paragraph is not None and not 1<=paragraph<=1000) or
                (seconds is not None and not 0<=seconds<=(v['duration'] or 0))):
                abort(400)
            if fid is None:
                execute('INSERT INTO version_feedback(job_id,category,comment,paragraph,source_seconds) VALUES(%s,%s,%s,%s,%s)',
                        (ident,category,comment,paragraph,seconds))
            else:
                execute('UPDATE version_feedback SET category=%s,comment=%s,paragraph=%s,source_seconds=%s WHERE id=%s AND job_id=%s',
                        (category,comment,paragraph,seconds,fid,ident))
        return redirect(url_for('result', ident=ident)+'#feedback')

    @app.get('/videos/<ident>/compare')
    @login
    def compare_versions(ident):
        v = video(ident)
        a,b = (job(request.args.get(key, '')) for key in ('a','b'))
        if a['video_id'] != ident or b['video_id'] != ident:
            abort(404)
        def text(j):
            if j['state'] == 'awaiting_review' and j['draft']:
                return [j['draft']['overview'], *j['draft']['scripts']]
            report = json.loads(Path(j['report']).read_text(encoding='utf-8')) if j['report'] and Path(j['report']).is_file() else {}
            approved = report.get('approved_story') or report.get('approved_scripts') or report.get('draft_story') or []
            return [report.get('text_summary') or (report.get('ai') or {}).get('overview') or '',
                    *(row['text'] if isinstance(row,dict) else row for row in approved)]
        left,right = text(a),text(b)
        diff = list(difflib.ndiff(left,right))
        return render_template('version_compare.html',v=v,a=a,b=b,diff=diff)

    @app.route('/jobs/<ident>/regenerate', methods=['GET', 'POST'])
    @login
    def regenerate(ident):
        from story import edited_story

        parent = job(ident)
        if parent['state'] != 'done' or parent['mode'] != 'review_story' or not parent['report']:
            abort(409)
        v = query('SELECT * FROM videos WHERE id=%s AND owner=%s AND deleted=0',
                  (parent['video_id'], g.user['id']), True)
        if not v:
            abort(404)
        report = json.loads(Path(parent['report']).read_text(encoding='utf-8'))
        if not report.get('approved_story'):
            abort(409)
        report['draft_story'] = report['approved_story']
        report['prior_narration_seconds'] = report.get('paragraph_narration_seconds', [])
        editor_job = dict(parent, draft=None, draft_saved_at=None, review_scripts={
            'approved': report['approved_story'], 'overview': report['ai']['overview']})
        if request.method == 'GET':
            return render_template('story_regenerate.html', j=editor_job, v=v, report=report,
                                   version_id=uuid.uuid4().hex)

        version_id = request.form.get('version_id', '')
        if not re.fullmatch(r'[0-9a-f]{32}', version_id):
            abort(400)
        edits = None
        try:
            edits = parse_draft(request.form, report)
            action = edited_story(report, edits)
        except ValueError as exc:
            editor_job['draft'] = edits
            return render_template('story_regenerate.html', j=editor_job, v=v, report=report,
                                   version_id=version_id, error=str(exc) or 'invalid_story_evidence'), 400
        dest = DATA/'jobs'/version_id/'analysis.json'
        created = False
        try:
            with connect() as c:
                if not c.execute('SELECT id FROM videos WHERE id=%s AND deleted=0 FOR UPDATE',
                                 (v['id'],)).fetchone():
                    abort(404)
                if not c.execute("SELECT id FROM jobs WHERE id=%s AND state='done' AND deleted=0 FOR UPDATE",
                                 (ident,)).fetchone():
                    abort(409)
                existing = c.execute('SELECT video_id FROM jobs WHERE id=%s', (version_id,)).fetchone()
                if existing:
                    if existing['video_id'] != v['id']:
                        abort(409)
                    return redirect(url_for('result', ident=version_id))
                capacity()
                dest.parent.mkdir(parents=True)
                created = True
                dest.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
                c.execute("""INSERT INTO jobs(id,video_id,mode,target,created,report,review_scripts,
                             output_language,auto_render) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,TRUE)""",
                          (version_id,v['id'],parent['mode'],parent['target'],now(),str(dest),
                           Jsonb(action),report['ai']['language']))
        except Exception:
            if created:
                shutil.rmtree(dest.parent, ignore_errors=True)
            raise
        return redirect(url_for('result', ident=version_id))

    @app.post('/jobs/<ident>/restore')
    @login
    def restore_version(ident):
        parent = job(ident)
        dest = DATA/'jobs'/uuid.uuid4().hex/'analysis.json'
        try:
            with connect() as c:
                # Match source deletion's lock order and keep the parent files live
                # until the new checkpoint is fully independent.
                v = c.execute('SELECT * FROM videos WHERE id=%s AND owner=%s AND deleted=0 FOR UPDATE',
                              (parent['video_id'],g.user['id'])).fetchone()
                if not v:
                    abort(404)
                j = c.execute('SELECT * FROM jobs WHERE id=%s AND deleted=0 FOR UPDATE',(ident,)).fetchone()
                if not j or j['mode']!='review_story' or j['auto_render']:
                    abort(409)
                checkpoint = DATA/'jobs'/ident/'analysis.json'
                if not checkpoint.is_file():
                    abort(409)
                analysis = json.loads(checkpoint.read_text(encoding='utf-8'))
                if j['state']=='done' and j['report'] and Path(j['report']).is_file():
                    report = json.loads(Path(j['report']).read_text(encoding='utf-8'))
                    approved = report.get('approved_story')
                    overview = report['ai']['overview']
                    subtitles = report.get('subtitle_options',{})
                    analysis['prior_narration_seconds'] = report.get('paragraph_narration_seconds', [])
                elif (j['state'] in ('queued','running') and not j['cancel']
                      and isinstance(j['review_scripts'],dict)):
                    snapshot = j['review_scripts']
                    approved = snapshot.get('approved')
                    overview = snapshot.get('overview')
                    subtitles = snapshot.get('subtitles',{})
                else:
                    abort(409)
                if not approved or len(approved)!=len(analysis.get('draft_story', [])):
                    abort(409)
                draft = dict(overview=overview, scripts=[item['text'] for item in approved],
                             sources=[','.join(map(str,item['sources'])) for item in approved],
                             ranges=[item.get('ranges',[]) for item in approved],
                             subtitles={**DEFAULT_SUBTITLES, **subtitles})
                new = dest.parent.name
                dest.parent.mkdir(parents=True)
                dest.write_text(json.dumps(analysis,ensure_ascii=False),encoding='utf-8')
                if j['state']=='done':
                    for filename in ('narration.wav', 'narration.json'):
                        source = checkpoint.parent / filename
                        if source.is_file():
                            shutil.copyfile(source, dest.parent / filename)
                c.execute("""INSERT INTO jobs(id,video_id,mode,target,state,stage,created,report,draft,draft_saved_at,output_language,elapsed)
                             VALUES(%s,%s,%s,%s,'awaiting_review','awaiting_review',%s,%s,%s,%s,%s,%s)""",
                          (new,j['video_id'],j['mode'],j['target'],now(),str(dest),Jsonb(draft),now(),
                           analysis['ai'].get('language'),analysis.get('analysis_elapsed')))
        except Exception:
            if dest.parent.is_dir():
                shutil.rmtree(dest.parent,ignore_errors=True)
            raise
        return redirect(url_for('result', ident=new))
