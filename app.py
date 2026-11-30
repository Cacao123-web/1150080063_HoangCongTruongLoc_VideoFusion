import json, os, re, secrets, shutil, time, uuid
from datetime import datetime, timezone, timedelta
from functools import wraps
from threading import Lock
from subprocess import TimeoutExpired
from urllib.parse import urlencode
from pathlib import Path
from flask import Flask, request, session, g, render_template, redirect, url_for, flash, abort, send_file, jsonify
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash, check_password_hash
from psycopg import IntegrityError
from psycopg.types.json import Jsonb
from db import ROOT, DATA, init, query, execute, connect, now, audit
from pipeline import MODES, USER_MODES, probe, youtube_url, interval_metrics, evaluate_report
from workspace import CATEGORIES, library_data, parse_draft, register as register_workspace, unread
from story import LANGUAGES, MODE as STORY_MODE, approved_story
from experiments import register_experiments
from duration import MAX_TARGET_SECONDS, clock, parse_target, validate_target
from password_reset import register_password_reset, valid_password

def create_app(testing=False):
    init()
    key=DATA/'session.key'
    if not key.exists(): key.write_text(secrets.token_hex(32),encoding='ascii')
    app=Flask(__name__)
    app.add_template_filter(clock, 'clock')
    app.jinja_env.globals['max_target_seconds'] = MAX_TARGET_SECONDS
    app.config.update(SECRET_KEY=os.environ.get('VF_SECRET_KEY') or key.read_text(),TESTING=testing,
        MAX_CONTENT_LENGTH=int(os.getenv('VF_MAX_UPLOAD_MB','500'))*1024**2,
        SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Lax',SESSION_COOKIE_SECURE=os.getenv('VF_HTTPS')=='1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    def t(vi,en): return en if session.get('lang')=='en' else vi
    def csrf():
        if 'csrf' not in session: session['csrf']=secrets.token_urlsafe(32)
        return session['csrf']
    @app.before_request
    def load_user():
        g.user=query('SELECT * FROM users WHERE id=%s',(session.get('uid',-1),),True)
        if g.user and (not g.user['active'] or session.get('sv')!=g.user['session_version']):
            lang=session.get('lang','vi'); session.clear(); session['lang']=lang; g.user=None
        if request.method=='POST':
            token = session.get('csrf')
            submitted = request.form.get('csrf', '').encode()
            if not token or not secrets.compare_digest(token.encode(), submitted): abort(400)
    @app.after_request
    def headers(r):
        r.headers['X-Content-Type-Options']='nosniff'; r.headers['X-Frame-Options']='DENY'
        r.headers['Referrer-Policy']='same-origin'
        r.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; form-action 'self'"
        if not request.path.startswith('/static/'): r.headers['Cache-Control']='no-store'
        return r
    def login(fn):
        @wraps(fn)
        def wrapped(*a,**k):
            if not g.user: return redirect(url_for('signin'))
            return fn(*a,**k)
        return wrapped
    def admin(fn):
        @wraps(fn)
        @login
        def wrapped(*a,**k):
            if g.user['role']!='admin': abort(403)
            return fn(*a,**k)
        return wrapped
    def video(ident,manage=False):
        v=query('SELECT * FROM videos WHERE id=%s AND deleted=0',(ident,),True)
        if not v: abort(404)
        if v['owner']!=g.user['id'] and not (manage and g.user['role']=='admin'): abort(403)
        return v
    def job(ident,manage=False):
        j=query('SELECT * FROM jobs WHERE id=%s AND deleted=0',(ident,),True)
        if not j: abort(404)
        if j.get('batch_id'):
            if not manage or g.user['role']!='admin': abort(403)
        else:
            video(j['video_id'],manage)
        return j
    def target(source=None):
        try:
            if 'target_minutes' in request.form or 'target_seconds' in request.form:
                seconds = parse_target(request.form.get('target_minutes'), request.form.get('target_seconds'))
            else:
                seconds = parse_target(request.form.get('minutes'), '0')
            return validate_target(seconds, source)
        except ValueError as exc:
            abort(400, description=target_error(str(exc), source))

    def target_error(code, source=None):
        if code == 'target_exceeds_source':
            return t(f'Hãy nhập thời lượng ngắn hơn video gốc ({clock(source)}).',
                     f'Enter a duration shorter than the original ({clock(source)}).')
        return t(f'Hãy nhập phút và giây nguyên, với giây từ 0–59 và tổng từ 1–{MAX_TARGET_SECONDS} giây.',
                 f'Enter whole minutes and seconds, with seconds from 0–59 and a total of 1–{MAX_TARGET_SECONDS} seconds.')
    def add_job(vid,mode,seconds,batch=None,*,auto_render=False, language=None):
        ident=uuid.uuid4().hex
        execute('INSERT INTO jobs(id,video_id,mode,target,created,batch_id,auto_render,output_language) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(ident,vid,mode,seconds,now(),batch,auto_render,language))
        return ident
    def capacity(needed=1):
        count=query("SELECT count(*) n FROM jobs j JOIN videos v ON j.video_id=v.id WHERE v.owner=%s AND j.batch_id IS NULL AND j.state IN ('queued','running') AND j.cancel=0",(g.user['id'],),True)['n']
        if count+needed>12: abort(429)
    register_workspace(app, login, video, job, capacity)
    register_password_reset(app, t)
    thumbnail_lock = Lock()
    @app.context_processor
    def context():
        return dict(t=t,csrf=csrf,me=g.user,modes=MODES,
                    task_status=lambda row:t(*task_labels(row)),
                    unread_notifications=lambda: unread(g.user['id']),
                    job_error=lambda code:t(*SOURCE_ERROR_MESSAGES[code]) if code in SOURCE_ERROR_MESSAGES else ERROR_MESSAGES.get(code,'Xử lý thất bại. Kiểm tra mô hình và công cụ cục bộ, rồi tạo lại tác vụ.'),
                    status=lambda s:t(*STATUS.get(s,(s,s))),mode_name=lambda s:t(*MODE_NAMES.get(s,(s,s))))
    @app.template_filter('localtime')
    def localtime(value):
        if not value: return '—'
        return (datetime.fromisoformat(value) if isinstance(value,str) else value).astimezone(timezone(timedelta(hours=7))).strftime('%d/%m/%Y %H:%M:%S')
    @app.route('/')
    def home(): return render_template('home.html')
    @app.route('/about')
    def about(): return render_template('info.html',page='about')
    @app.route('/guide')
    def guide(): return render_template('info.html',page='guide')
    @app.post('/language')
    def language():
        session['lang']='en' if request.form.get('lang')=='en' else 'vi'
        if g.user: execute('UPDATE users SET ui_language=%s WHERE id=%s',(session['lang'],g.user['id']))
        path=request.form.get('next','/')
        return redirect(path if path.startswith('/') and not path.startswith('//') else '/')
    @app.route('/register',methods=['GET','POST'])
    def register():
        if request.method=='POST':
            name=request.form.get('username','').strip().lower(); email=request.form.get('email','').strip().lower(); password=request.form.get('password','')
            if not re.fullmatch(r'[a-z0-9_]{3,30}',name) or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email) or len(email)>200 or not valid_password(password):
                flash(t('Tên tài khoản 3–30 ký tự a-z, 0-9, _; email hợp lệ; mật khẩu 10–128 ký tự.','Username: 3–30 lowercase letters, digits or _; valid email; password: 10–128 characters.'),'error')
            elif password!=request.form.get('confirm'):
                flash(t('Hai mật khẩu không khớp.','Passwords do not match.'),'error')
            else:
                try:
                    uid=execute('INSERT INTO users(username,email,password,created) VALUES(%s,%s,%s,%s) RETURNING id',(name,email,generate_password_hash(password),now()))
                    audit(uid,'register'); flash(t('Đăng ký thành công. Hãy đăng nhập.','Account created. Please sign in.')); return redirect(url_for('signin'))
                except IntegrityError: flash(t('Tên tài khoản hoặc email đã được sử dụng.','Username or email already exists.'),'error')
        return render_template('auth.html',register=True)
    @app.route('/login',methods=['GET','POST'])
    def signin():
        if request.method=='POST':
            ip=request.remote_addr or 'local'; execute('DELETE FROM login_attempts WHERE created<%s',(time.time()-900,))
            if query('SELECT count(*) n FROM login_attempts WHERE ip=%s',(ip,),True)['n']>=15: abort(429)
            execute('INSERT INTO login_attempts(ip,created) VALUES(%s,%s)',(ip,time.time()))
            name=request.form.get('username','').strip().lower(); password=request.form.get('password','')
            u=query('SELECT * FROM users WHERE username=%s OR email=%s',(name,name),True)
            if u and u['active'] and len(password)<=128 and check_password_hash(u['password'],password):
                lang=u['ui_language'] or session.get('lang','vi'); session.clear(); session.update(uid=u['id'],sv=u['session_version'],lang=lang); session.permanent=True
                execute('UPDATE users SET last_login=%s WHERE id=%s',(now(),u['id'])); execute('DELETE FROM login_attempts WHERE ip=%s',(ip,)); audit(u['id'],'login')
                return redirect(url_for('admin_dashboard' if u['role']=='admin' else 'dashboard'))
            flash(t('Thông tin không đúng hoặc tài khoản đã bị khóa.','Invalid credentials or inactive account.'),'error')
        return render_template('auth.html',register=False)
    @app.post('/logout')
    @login
    def logout():
        audit(g.user['id'],'logout'); lang=session.get('lang','vi'); session.clear(); session['lang']=lang
        return redirect(url_for('home'))
    @app.route('/account',methods=['GET','POST'])
    @login
    def account():
        if request.method=='POST':
            if not check_password_hash(g.user['password'],request.form.get('current','')):
                flash(t('Mật khẩu hiện tại không đúng.','Current password is incorrect.'),'error')
            else:
                email=request.form.get('email','').strip().lower(); pw=request.form.get('password','')
                if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email) or len(email)>200 or (pw and not valid_password(pw)): abort(400)
                if pw!=request.form.get('confirm',''): abort(400)
                try:
                    updated=execute('UPDATE users SET email=%s,password=%s,session_version=session_version+1 WHERE id=%s AND session_version=%s RETURNING id',(email,generate_password_hash(pw) if pw else g.user['password'],g.user['id'],g.user['session_version']))
                    if not updated: return redirect(url_for('signin'))
                    session['sv']=g.user['session_version']+1; audit(g.user['id'],'account_update'); flash(t('Đã lưu thông tin.','Account updated.')); return redirect(url_for('account'))
                except IntegrityError: flash(t('Email đã được sử dụng.','Email already exists.'),'error')
        return render_template('account.html')

    @app.post('/account/preferences')
    @login
    def preferences():
        name=request.form.get('display_name','').strip()
        lang=request.form.get('language')
        minutes=request.form.get('minutes',type=int)
        if len(name)>80 or lang not in LANGUAGES or minutes is None or not 1<=minutes<=10: abort(400)
        execute('UPDATE users SET display_name=%s,ui_language=%s,default_minutes=%s WHERE id=%s',
                (name,lang,minutes,g.user['id']))
        session['lang']=lang
        flash(t('Đã lưu tùy chọn.','Preferences saved.'))
        return redirect(url_for('account'))
    def story_output_language(mode):
        if mode != STORY_MODE:
            return None
        automatic = gemini_enabled()
        language = request.form.get('output_language', 'auto' if automatic else t('vi', 'en'))
        if language == 'auto' and automatic:
            return None
        if language not in LANGUAGES:
            abort(400)
        return language

    def gemini_enabled():
        import gemini_ai
        try:
            return gemini_ai.provider() == 'gemini'
        except gemini_ai.GeminiError:
            return False

    app.jinja_env.globals['gemini_enabled'] = gemini_enabled

    def check_ai(mode):
        import gemini_ai
        from local_ai import check_ready
        if mode == STORY_MODE and gemini_ai.provider() == 'gemini':
            gemini_ai.check_ready(story_output_language(mode))
        else:
            check_ready(mode.startswith('review'), story_output_language(mode) or
                        ('en' if mode.endswith('_en') else 'vi'))

    def ai_error(exc):
        return t(*SOURCE_ERROR_MESSAGES.get(str(exc), (
            'Công cụ AI cục bộ chưa sẵn sàng.', 'Local AI tools are unavailable.')))

    @app.route('/studio',methods=['GET','POST'])
    @login
    def studio():
        if request.method=='POST':
            capacity(); seconds=target(); ident=uuid.uuid4().hex; mode=request.form.get('mode','fusion')
            if mode not in (*USER_MODES, STORY_MODE): abort(400)
            if mode!='fusion':
                try: check_ai(mode)
                except RuntimeError as exc:
                    flash(ai_error(exc),'error'); return redirect(url_for('studio'))
            source=request.form.get('source','upload'); path=None; duration=None; url=None
            title=request.form.get('title','').strip()[:200]
            if source=='youtube':
                try: url=youtube_url(request.form.get('url',''))
                except ValueError:
                    flash(t('Hãy nhập liên kết video YouTube HTTPS hợp lệ.','Enter a valid HTTPS YouTube video URL.'),'error'); return redirect(url_for('studio'))
                title=title or 'YouTube video'
            elif source=='upload':
                f=request.files.get('video'); suffix=Path(f.filename or '').suffix.lower() if f else ''
                if suffix not in ('.mp4','.mov','.mkv','.webm','.avi'):
                    flash(t('Chọn tệp MP4, MOV, MKV, WEBM hoặc AVI.','Choose an MP4, MOV, MKV, WEBM or AVI file.'),'error'); return redirect(url_for('studio'))
                folder=DATA/'videos'/ident; folder.mkdir(parents=True); path=str(folder/('source'+suffix))
                try:
                    f.save(path); meta=probe(path); duration=meta['duration']; title=title or Path(f.filename).name[:200]
                except Exception:
                    shutil.rmtree(folder,ignore_errors=True)
                    flash(t('Không đọc được video. Kiểm tra tệp, giới hạn 2 giờ và cài đặt FFmpeg.','Cannot read video. Check the file, 2-hour limit and FFmpeg installation.'),'error'); return redirect(url_for('studio'))
                try:
                    validate_target(seconds, duration)
                except ValueError as exc:
                    shutil.rmtree(folder, ignore_errors=True)
                    abort(400, description=target_error(str(exc), duration))
            else: abort(400)
            execute('INSERT INTO videos(id,owner,title,source,url,path,duration,created) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(ident,g.user['id'],title,source,url,path,duration,now()))
            jid=add_job(ident,mode,seconds,auto_render=mode==STORY_MODE,language=story_output_language(mode)); audit(g.user['id'],'upload',ident)
            return redirect(url_for('result',ident=jid))
        return render_template('studio.html', recent=library_data(g.user['id'], MultiDict(), facets=False)['videos'][:4])
    @app.route('/videos')
    @login
    def library():
        def library_page(page):
            filters=request.args.to_dict()
            filters['page']=page
            return url_for('library')+'?'+urlencode(filters)
        return render_template('videos.html', library_page=library_page, **library_data(g.user['id'], request.args))

    @app.get('/videos/<ident>/thumbnail')
    @login
    def thumbnail(ident):
        return source_thumbnail(video(ident))

    def source_thumbnail(v):
        ident=v['id']
        image=DATA/'videos'/ident/'thumbnail.jpg'
        if v['path'] and not image.is_file():
            with thumbnail_lock:
                if not image.is_file():
                    try:
                        from pipeline import run
                        pixels=run(['ffmpeg','-nostdin','-v','error','-threads','1','-i',v['path'],
                                    '-frames:v','1','-filter_threads','1','-vf','scale=320:-2',
                                    '-threads','1','-f','image2pipe','-vcodec','mjpeg','pipe:1'],10)
                        if pixels:
                            image.parent.mkdir(parents=True,exist_ok=True)
                            image.write_bytes(pixels)
                    except (OSError,RuntimeError,TimeoutExpired):
                        pass
        return send_file(image) if image.is_file() else redirect(url_for('static',filename='public-icon.svg'))
    @app.route('/videos/<ident>')
    @login
    def video_detail(ident):
        v=video(ident); jobs=query('SELECT * FROM jobs WHERE video_id=%s AND deleted=0 AND batch_id IS NULL ORDER BY created DESC',(ident,))
        return render_template('video.html',v=v,jobs=jobs,folders=query('SELECT * FROM video_folders WHERE owner=%s ORDER BY name',(g.user['id'],)))
    @app.post('/videos/<ident>/rerun')
    @login
    def rerun(ident):
        v=video(ident); capacity(); mode=request.form.get('mode','fusion')
        seconds=target(v['duration'])
        if mode not in (*USER_MODES, STORY_MODE): abort(400)
        if mode!='fusion':
            try: check_ai(mode)
            except RuntimeError as exc:
                flash(ai_error(exc),'error')
                return redirect(url_for('video_detail',ident=ident))
        jid=add_job(ident,mode,seconds,auto_render=mode==STORY_MODE,language=story_output_language(mode)); return redirect(url_for('result',ident=jid))
    @app.post('/videos/<ident>/delete')
    @login
    def delete_video(ident):
        video(ident,manage=True)
        with connect() as c:
            c.execute('UPDATE videos SET deleted=1 WHERE id=%s',(ident,))
            c.execute('UPDATE jobs SET cancel=1,deleted=1 WHERE video_id=%s',(ident,))
        audit(g.user['id'],'delete_video',ident); flash(t('Đã ẩn video. Tác vụ liên quan sẽ dừng trước khi xóa tệp.','Video removed. Related workers will stop before files are deleted.'))
        return redirect(url_for('admin_videos' if request.form.get('admin') and g.user['role']=='admin' else 'library'))
    @app.route('/jobs/<ident>')
    @login
    def result(ident):
        j=job(ident,manage=g.user['role']=='admin')
        if j.get('batch_id'): return redirect(url_for('experiments',batch=j['batch_id']))
        v=video(j['video_id']); report=None
        if j['state']=='failed' and j['error']=='processing_failed' and v['source']=='youtube' and not v['path']:
            # Older workers collapsed source errors into a generic processing failure.
            j=dict(j,stage='download',error='youtube_download_failed')
        if j['report'] and Path(j['report']).exists(): report=json.loads(Path(j['report']).read_text(encoding='utf-8'))
        return render_template('result.html',j=j,v=v,report=report,categories=CATEGORIES,
                               feedback_items=query('SELECT * FROM version_feedback WHERE job_id=%s ORDER BY id',(ident,)) if report else [])
    @app.post('/jobs/<ident>/approve')
    @login
    def approve_script(ident):
        j=job(ident)
        if j['state']!='awaiting_review' or j['cancel']: abort(409)
        report=json.loads(Path(j['report']).read_text(encoding='utf-8'))
        revision=(j['draft_revision'] if 'revision' not in request.form and j['draft'] is None
                  else request.form.get('revision', -1, type=int))
        scripts=[s.strip() for s in request.form.getlist('scripts')]
        if any(not s or len(s)>4000 for s in scripts): abort(400)
        if j['mode']==STORY_MODE:
            if not report.get('draft_story'): abort(409)
            try:
                submitted=parse_draft(request.form,report)
            except ValueError:
                abort(400)
            if revision != j['draft_revision'] or (j['draft'] is not None and submitted != j['draft']):
                abort(409)
            sources=submitted['sources']
            overview=submitted['overview'].strip()
            try:
                from local_ai import matches_output_language
                if len(overview)>2000 or not matches_output_language(overview, report['ai']['language']):
                    raise ValueError('ai_output_language')
                items=approved_story(report, scripts, sources)
                for item,ranges in zip(items,submitted['ranges']):
                    if ranges:
                        item['ranges']=ranges
                scripts={'approved':items,'overview':overview,'subtitles':submitted['subtitles']}
            except ValueError as exc:
                message = SOURCE_ERROR_MESSAGES.get(str(exc)) if str(exc)=='story_narration_voice' else None
                flash(t(*(message or ('Hãy giữ đúng ngôn ngữ và nhập mã đoạn nguồn hợp lệ cho mỗi lời kể đã sửa.',
                                      'Keep the output language and enter valid source IDs for each edited paragraph.'))))
                v=video(j['video_id'])
                return render_template('result.html',j=j,v=v,report=report,submitted_overview=overview,
                                       submitted_scripts=scripts,submitted_sources=sources,categories=CATEGORIES,feedback_items=[]),400
        elif len(scripts)!=len(report['selected']): abort(400)
        capacity()
        with connect() as c:
            row=c.execute("UPDATE jobs SET review_scripts=%s,state='queued',stage='queued',started=NULL,finished=NULL,error=NULL WHERE id=%s AND state='awaiting_review' AND cancel=0 AND deleted=0 AND draft_revision=%s RETURNING id",(Jsonb(scripts),ident,revision)).fetchone()
            if not row: abort(409)
        audit(g.user['id'],'approve_script',ident)
        return redirect(url_for('result',ident=ident))
    @app.post('/jobs/<ident>/story-language')
    @login
    def story_language(ident):
        j=job(ident)
        if j['mode']!=STORY_MODE or j['state']!='awaiting_review' or j['cancel']: abort(409)
        lang=request.form.get('language')
        if lang not in LANGUAGES: abort(400)
        action={'language':lang}
        if request.form.get('correct_source')=='1':
            action['source_language']=lang
        capacity()
        with connect() as c:
            row=c.execute("UPDATE jobs SET review_scripts=%s,draft=NULL,draft_revision=draft_revision+1,draft_saved_at=NULL,state='queued',stage='queued',started=NULL,finished=NULL,error=NULL WHERE id=%s AND state='awaiting_review' AND cancel=0 AND deleted=0 AND draft_revision=%s RETURNING id",
                          (Jsonb(action),ident,request.form.get('revision',0,type=int))).fetchone()
            if not row: abort(409)
        return redirect(url_for('result',ident=ident))
    @app.post('/jobs/<ident>/revise')
    @login
    def revise_script(ident):
        j=job(ident)
        checkpoint=DATA/'jobs'/ident/'analysis.json'
        if j['state']!='failed' or j['auto_render'] or not j['mode'].startswith('review') or not checkpoint.is_file(): abort(409)
        report=json.loads(checkpoint.read_text(encoding='utf-8'))
        execute("UPDATE jobs SET state='awaiting_review',stage='awaiting_review',auto_render=FALSE,cancel=0,error=NULL,finished=NULL,report=%s,elapsed=%s WHERE id=%s AND state='failed'",
                (str(checkpoint),report['analysis_elapsed'],ident))
        return redirect(url_for('result',ident=ident))
    @app.get('/jobs/<ident>/status')
    @login
    def job_status(ident):
        j=job(ident)
        elapsed=j['elapsed'] or 0
        if j['state']=='running' and j['started']:
            started=j['started'] if isinstance(j['started'],datetime) else datetime.fromisoformat(j['started'])
            elapsed=(elapsed if j.get('review_scripts') else 0)+max(0,(now()-started).total_seconds())
        position=None
        queue_message=None
        waiting=None
        if j['state']=='queued':
            health=app.extensions.get('queue_health', {})
            busy=query("SELECT EXISTS(SELECT 1 FROM jobs WHERE state='running') AS active",one=True)['active']
            created=j['created'] if isinstance(j['created'],datetime) else datetime.fromisoformat(j['created'])
            waiting=max(0,(now()-created).total_seconds())
            if health.get('retrying'):
                queue_message=t('Hàng đợi tạm lỗi. Hệ thống đang tự thử lại.','The queue hit a temporary error and is retrying.')
            elif time.monotonic()-health.get('heartbeat',-float('inf'))>20 and not busy:
                queue_message=t('Bộ xử lý nền chưa phản hồi. Tác vụ vẫn nằm trong hàng đợi.',
                                'The background scheduler has not responded. Your job remains queued.')
            elif busy:
                queue_message=t('Đang xử lý một tác vụ khác. Bản của bạn sẽ tự bắt đầu khi đến lượt.',
                                'Another job is processing. Yours will start automatically when it reaches the front.')
            else:
                queue_message=t('Đang chờ bộ xử lý nhận tác vụ.','Waiting for the worker to pick up this job.')
            position=query("SELECT count(*) n FROM jobs j JOIN videos v ON v.id=j.video_id JOIN users u ON u.id=v.owner WHERE j.state='queued' AND j.cancel=0 AND j.deleted=0 AND v.deleted=0 AND (u.active=1 OR j.batch_id IS NOT NULL) AND (j.created,j.queue_order)<=(%s,%s)",(j['created'],j['queue_order']),True)['n']
        details={}
        if j['state']=='running' and j['started'] and j['mode']=='review_story':
            try:
                snapshot=json.loads((DATA/'jobs'/ident/'progress.json').read_text(encoding='utf-8'))
                if snapshot['stage']==j['stage'] and datetime.fromisoformat(snapshot['updated'])>=started:
                    details=snapshot
            except (OSError, ValueError, KeyError):
                pass
        return jsonify(state=j['state'],stage=t(*STATUS.get(j['stage'],(j['stage'],j['stage']))),elapsed=round(elapsed,1),
                       queue_position=position,queue_message=queue_message,waiting_seconds=round(waiting,1) if waiting is not None else None,cancel_requested=bool(j['cancel']),
                       completed_parts=details.get('completed'),total_parts=details.get('total'),
                       updated_at=details.get('updated'),stage_started_at=details.get('stage_started'))
    @app.post('/jobs/<ident>/cancel')
    @login
    def cancel(ident):
        job(ident,manage=True); execute("UPDATE jobs SET cancel=1 WHERE id=%s AND state IN ('queued','running','awaiting_review')",(ident,)); audit(g.user['id'],'cancel_job',ident)
        return redirect(url_for('admin_jobs' if g.user['role']=='admin' and request.form.get('admin') else 'result',**({} if g.user['role']=='admin' and request.form.get('admin') else {'ident':ident})))
    @app.post('/jobs/<ident>/delete')
    @login
    def delete_job(ident):
        j=job(ident,manage=True); execute('UPDATE jobs SET cancel=1,deleted=1 WHERE id=%s',(ident,)); audit(g.user['id'],'delete_job',ident)
        return redirect(url_for('admin_jobs') if request.form.get('admin') and g.user['role']=='admin' else url_for('video_detail',ident=j['video_id']))
    @app.route('/media/<ident>/<kind>')
    @login
    def media(ident,kind):
        j=job(ident); v=video(j['video_id'])
        if kind=='original': path=v['path']; mime=None
        elif kind=='summary': path=j['output'] if j['state']=='done' else None; mime='video/mp4'
        elif kind=='report': path=j['report'] if j['state']=='done' else None; mime='application/json'
        elif kind in ('subtitles','captions','text','script') and j['state']=='done' and j['report']:
            filename,mime={'subtitles':('subtitles.srt','text/plain; charset=utf-8'),'captions':('subtitles.vtt','text/vtt; charset=utf-8'),'text':('summary.txt','text/plain; charset=utf-8'),'script':('script.txt','text/plain; charset=utf-8')}[kind]
            path=str(Path(j['report']).parent/filename)
        else: abort(404)
        if not path or not Path(path).is_file(): abort(404)
        return send_file(path,mimetype=mime,as_attachment=request.args.get('download')=='1',download_name=Path(path).name,conditional=True)
    register_experiments(app, admin, target, t, source_thumbnail,
                         lambda s: t(*STATUS.get(s,(s,s))),
                         lambda code: context()['job_error'](code), localtime)

    @app.post('/jobs/<ident>/evaluate')
    @admin
    def evaluate(ident):
        j=job(ident,manage=True)
        if j.get('batch_id'): return redirect(url_for('experiments',batch=j['batch_id'],quality=1)+'#experiment-quality')
        video(j['video_id'])
        if j['state']!='done': abort(400)
        try:
            ref=json.loads(request.form.get('intervals','[]'))
            if not isinstance(ref,list) or not ref: raise ValueError()
            report=json.loads(Path(j['report']).read_text(encoding='utf-8'))
            interval_metrics([],ref,report['source_duration'])
            text=request.form.get('reference_text','').strip()
            with connect() as c:
                current=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(j['id'],)).fetchone()
                reference={'intervals':ref,'text':text}
                c.execute('UPDATE jobs SET reference=%s WHERE id=%s',(Jsonb(reference),j['id']))
                if current['state']!='done' or not current['report']: abort(409)
                data=json.loads(Path(current['report']).read_text(encoding='utf-8'))
                data['metrics']=evaluate_report(data,reference)
                data['metrics']['evaluated_at']=now().isoformat()
                temporary=Path(current['report']).with_suffix('.tmp')
                temporary.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
                temporary.replace(current['report'])
            flash(t('Đã tính chỉ số từ bản tham chiếu bạn nhập.','Metrics calculated from your reference.'))
        except (ValueError,TypeError,KeyError):
            flash(t('Nhập JSON các đoạn hợp lệ, ví dụ [[0, 10], [30, 45]], nằm trong thời lượng video.','Enter valid reference intervals, e.g. [[0, 10], [30, 45]], within the video duration.'),'error')
        return redirect(url_for('result',ident=ident))
    @app.get('/admin')
    @admin
    def admin_dashboard():
        counts={k:query(sql,one=True)['n'] for k,sql in {'users':'SELECT count(*) n FROM users','videos':'SELECT count(*) n FROM videos WHERE deleted=0','jobs':'SELECT count(*) n FROM jobs WHERE deleted=0','failed':"SELECT count(*) n FROM jobs WHERE state='failed' AND deleted=0"}.items()}
        daily=query("SELECT (created::timestamptz AT TIME ZONE 'Asia/Ho_Chi_Minh')::date AS day,count(*) n FROM users GROUP BY day ORDER BY day DESC LIMIT 30")
        monthly=query("SELECT to_char(created::timestamptz AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM') AS month,count(*) n FROM jobs WHERE deleted=0 GROUP BY month ORDER BY month DESC LIMIT 12")
        states=query('SELECT state,count(*) n FROM jobs WHERE deleted=0 GROUP BY state')
        return render_template('admin.html',page='dashboard',counts=counts,daily=daily,monthly=monthly,states=states)
    @app.get('/admin/users')
    @admin
    def admin_users():
        term=request.args.get('q','')[:100]; start=request.args.get('start',''); end=request.args.get('end',''); state=request.args.get('state','')
        sql="SELECT * FROM users WHERE (username LIKE %s OR email LIKE %s)"; params=['%'+term+'%']*2
        if start: sql+=" AND (created::timestamptz AT TIME ZONE 'Asia/Ho_Chi_Minh')::date>=%s"; params.append(start)
        if end: sql+=" AND (created::timestamptz AT TIME ZONE 'Asia/Ho_Chi_Minh')::date<=%s"; params.append(end)
        if state in ('0','1'): sql+=' AND active=%s'; params.append(int(state))
        return render_template('admin.html',page='users',users=query(sql+' ORDER BY created DESC',params))
    @app.post('/admin/users/<int:uid>/toggle')
    @admin
    def toggle_user(uid):
        u=query('SELECT * FROM users WHERE id=%s',(uid,),True)
        if not u: abort(404)
        if uid==g.user['id'] or u['role']=='admin': abort(400)
        with connect() as c:
            c.execute('UPDATE users SET active=1-active,session_version=session_version+1 WHERE id=%s',(uid,))
            if u['active']: c.execute("UPDATE jobs SET cancel=1 WHERE video_id IN (SELECT id FROM videos WHERE owner=%s) AND batch_id IS NULL AND state IN ('queued','running')",(uid,))
        audit(g.user['id'],'toggle_user',str(uid)); return redirect(url_for('admin_users'))
    @app.get('/admin/videos')
    @admin
    def admin_videos():
        return render_template('admin.html',page='videos',videos=query('SELECT v.*,u.username FROM videos v JOIN users u ON v.owner=u.id WHERE v.deleted=0 ORDER BY v.created DESC'))
    @app.get('/admin/jobs')
    @admin
    def admin_jobs():
        return render_template('admin.html',page='jobs',jobs=query('SELECT j.*,v.title,u.username FROM jobs j JOIN videos v ON j.video_id=v.id JOIN users u ON v.owner=u.id WHERE j.deleted=0 AND v.deleted=0 ORDER BY j.created DESC'))
    @app.get('/admin/logs')
    @admin
    def admin_logs():
        return render_template('admin.html',page='logs',logs=query('SELECT a.*,u.username FROM audit a LEFT JOIN users u ON a.actor=u.id ORDER BY a.id DESC LIMIT 500'))
    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(413)
    @app.errorhandler(429)
    def error(e):
        detail = e.description if e.code == 400 and e.description != type(e).description else None
        return render_template('error.html',code=e.code,detail=detail),e.code
    return app

TASK_PHASES = {
    'analysis': ('Đang phân tích', 'Analyzing'),
    'render': ('Đang dựng', 'Rendering'),
}


def task_labels(row):
    state = row.get('state')
    if state == 'running':
        phase = 'render' if row.get('stage') in ('render', 'narrate') else 'analysis'
        return TASK_PHASES[phase]
    return STATUS.get(state, ('—', '—'))


MODE_NAMES={'visual':('Chỉ hình ảnh','Visual only'),'audio':('Chỉ âm thanh','Audio only'),'text':('Chỉ ngôn ngữ','Language only'),'fusion':('Kết hợp ba nguồn','Fixed fusion'),'adaptive':('Kết hợp thích ứng (thử nghiệm)','Adaptive fusion (experimental)')}
STATUS={s:(vi,en) for s,vi,en in [('queued','Đang chờ','Queued'),('running','Đang xử lý','Processing'),('done','Hoàn thành','Completed'),('failed','Thất bại','Failed'),('cancelled','Đã hủy','Cancelled'),('not_applicable','Không áp dụng','Not applicable'),('starting','Khởi động','Starting'),('download','Tải YouTube','Downloading YouTube'),('visual','Phân tích hình ảnh','Visual analysis'),('audio','Phân tích âm thanh','Audio analysis'),('transcribe','Nhận dạng lời nói','Speech recognition'),('score','Chọn nội dung','Selecting segments'),('render','Ghép cảnh','Assembling scenes'),('export','Xuất kết quả','Exporting output')]}

MODE_NAMES.update({'ai':('AI phân tích · Tiếng Việt','AI analysis · Vietnamese'),'review':('AI review · Giọng Việt','AI review · Vietnamese voice'),'ai_en':('AI phân tích · Tiếng Anh','AI analysis · English'),'review_en':('AI review · Giọng Anh','AI review · English voice')})
STATUS.update({'ai_vision':('AI mô tả cảnh','AI scene descriptions'),'ai_summary':('AI tổng hợp nội dung','AI content summary'),'narrate':('Tạo giọng đọc và dựng review','Narration and review rendering')})
STATUS.update({'read':('Đọc video','Reading video'),'script':('Viết tổng quan và lời kể','Writing overview and narration'),
    'gemini_parts': ('Kiểm tra các phần video', 'Checking video parts'),
    'gemini_prepare': ('Chuẩn bị bản video gửi Gemini', 'Preparing video for Gemini'),
    'gemini_upload': ('Gửi video và chờ Google xử lý tệp', 'Uploading and processing the file at Google'),
    'gemini_analyze': ('Gemini phân tích hình ảnh và âm thanh', 'Gemini is analyzing video and audio'),
    'subtitles':('Tạo phụ đề','Creating subtitles'),
    'awaiting_review':('Chờ duyệt kịch bản','Awaiting script approval'),'narrate':('Tạo giọng đọc','Synthesizing narration')})
SOURCE_ERROR_MESSAGES={
    'experiment_source_missing': ('Tệp nguồn thực nghiệm không còn trên máy chủ.', 'The experiment source file is no longer on the server.'),
    'gemini_provider': ('VF_AI_PROVIDER phải là local hoặc gemini.', 'Set VF_AI_PROVIDER to local or gemini.'),
    'gemini_missing_key': ('Hãy điền GEMINI_API_KEY trong tệp .env.', 'Set GEMINI_API_KEY in .env.'),
    'gemini_sdk': ('Cần cài SDK google-genai.', 'Install the google-genai SDK.'),
    'gemini_piper': ('Cần cài Piper và giọng đọc phù hợp.', 'Install Piper and the matching voice.'),
    'gemini_ffmpeg': ('Cần FFmpeg và ffprobe trong PATH.', 'Add FFmpeg and ffprobe to PATH.'),
    'gemini_key': ('Google từ chối khóa Gemini.', 'Google rejected the Gemini API key.'),
    'gemini_permission': ('Dự án Google thiếu quyền gọi Gemini.', 'The Google project lacks Gemini access.'),
    'gemini_model': ('Google không tìm thấy model Gemini đã cấu hình.', 'Google could not find the configured Gemini model.'),
    'gemini_not_found': ('Google không còn tìm thấy tệp đã gửi.', 'Google could no longer find the uploaded file.'),
    'gemini_quota': ('Gemini đang giới hạn quota. Xem giới hạn trong AI Studio.', 'Gemini rate or quota limit reached. Check AI Studio.'),
    'gemini_network': ('Kết nối Gemini bị gián đoạn hoặc hết thời gian chờ.', 'The Gemini connection failed or timed out.'),
    'gemini_request': ('Google từ chối yêu cầu Gemini. Kiểm tra model và cấu hình.', 'Google rejected the Gemini request. Check the model and configuration.'),
    'gemini_output': ('Gemini trả dữ liệu không hợp lệ sau khi thử lại.', 'Gemini returned invalid data after retrying.'),
    'gemini_empty': ('Gemini trả phản hồi rỗng.', 'Gemini returned an empty response.'),
    'gemini_blocked': ('Google đã chặn phản hồi Gemini cho nội dung này.', 'Google blocked the Gemini response for this content.'),
    'gemini_truncated': ('Phản hồi Gemini vượt giới hạn đầu ra.', 'The Gemini response exceeded the output limit.'),
    'gemini_media_size': ('Bản video gửi Gemini vượt giới hạn tải lên.', 'The Gemini video copy exceeds the upload limit.'),
    'gemini_file_processing': ('Google chưa xử lý được tệp video đã gửi.', 'Google could not process the uploaded video.'),
    'story_language_uncertain':('Chưa xác định được ngôn ngữ. Mở kịch bản để chọn tiếng Việt hoặc tiếng Anh.',
                                'The language could not be determined. Open the script to choose Vietnamese or English.'),
    'story_insufficient_evidence':('Nguồn chưa có đủ bằng chứng rõ để viết lời kể. Kiểm tra nguồn hoặc thử video khác.',
                                   'There is insufficient clear evidence for narration. Check the source or try a different video.'),
    'story_narration_unsupported':('Lời kể vẫn có chi tiết chưa được nguồn xác nhận sau khi hệ thống tự thử lại.',
                                    'The narration still contained unsupported details after automatic retries.'),
    'invalid_story_output':('MP4 xuất ra thiếu video, âm thanh hoặc phụ đề.',
                            'The exported MP4 is missing video, audio, or subtitles.'),
    'empty_narration':('Bộ tạo giọng đọc không sinh âm thanh cho một đoạn lời kể.',
                       'The voice synthesizer returned no audio for a narration passage.'),
    'invalid_story_evidence':('Lời kể có đoạn thiếu bằng chứng hợp lệ. Kiểm tra các đoạn nguồn trước khi dựng.',
                              'Some narration lacks valid source evidence. Check the cited source ranges before rendering.'),
    'ai_output_language':('Tổng quan hoặc lời kể sai ngôn ngữ. Chọn lại ngôn ngữ hoặc sửa trước khi dựng.',
                          'The overview or narration uses the wrong language. Choose the language again or edit before rendering.'),
    'story_request_timeout':('Ollama chưa trả lời trong giới hạn của bước đang chạy. Các phần đã lưu sẽ được dùng lại khi tiếp tục.',
                             'Ollama did not respond within this step’s time limit. Saved parts will be reused when resuming.'),
    'story_draft_too_long':('Mô hình không tạo được kịch bản ngắn trong giới hạn. Hãy thử tạo lại từ phần phân tích đã lưu.',
                            'The model could not draft a concise script within its limit. Try again using the saved analysis.'),
    'story_narration_voice':('Lời kể phải dùng ngôi thứ ba. Hãy sửa các câu xưng tôi hoặc nói trực tiếp với khán giả.',
                             'Use third-person narration. Rewrite sentences that speak in first person or address the viewer.'),
    'narration_too_long':('Lời kể vượt thời lượng đã chọn ở tốc độ đọc bình thường. Hãy rút gọn kịch bản hoặc tạo bản mới với thời lượng dài hơn.',
                          'The narration exceeds the target at normal speaking speed. Shorten the script or create a new job with a longer target.'),
    'story_scene_too_short':('Các đoạn nguồn đã dẫn quá ngắn cho lời kể. Hãy chọn thêm đoạn phù hợp hoặc rút gọn kịch bản.',
                             'The cited source ranges are too short. Add relevant ranges or shorten the narration.'),
    'youtube_rate_limited':('YouTube giới hạn yêu cầu tải (HTTP 429).','YouTube rate-limited the download (HTTP 429).'),
    'youtube_verification_required':('YouTube yêu cầu xác nhận người dùng để tải video.','YouTube requires user verification to download this video.'),
    'youtube_download_failed':('Không tải được video từ YouTube.','The video could not be downloaded from YouTube.'),
    'video_too_long':('Nguồn YouTube vượt giới hạn thời lượng hoặc không có thời lượng hợp lệ.','The YouTube source exceeds the duration limit or has no valid duration.'),
    'invalid_target':('Thời lượng tóm tắt phải từ 1 đến 600 giây.','The summary duration must be between 1 and 600 seconds.'),
    'target_exceeds_source':('Thời lượng tóm tắt phải ngắn hơn video gốc. Hãy tạo lại với thời lượng ngắn hơn.','The summary duration must be shorter than the original. Create a new task with a shorter duration.'),
    'target_duration_unmet':('Không thể đạt thời lượng yêu cầu trong khoảng ±10% với nội dung và nhịp kể tự nhiên. Hãy thử thời lượng khác.','The requested duration could not be reached within ±10% with the available content and natural narration. Try a different duration.'),
    'file_too_large':('Video YouTube vượt giới hạn kích thước tệp.','The YouTube video exceeds the file size limit.'),
}
MODE_NAMES[STORY_MODE]=('Tạo video tóm tắt có lời kể','Create a narrated video summary')
STATUS.update({'validate_story':('Kiểm tra kịch bản và bằng chứng','Validating script and evidence'),
               'export':('Xuất MP4','Exporting MP4')})
STATUS['ai_merge']=('AI tổng hợp các nhóm nội dung','AI merging evidence groups')
ERROR_MESSAGES={'server_restarted':'Tác vụ bị gián đoạn khi server khởi động lại. Hãy tạo lại từ video đã lưu.',
    'ai_output_language':'Mô hình trả về nội dung sai ngôn ngữ. Hãy thử lại với đoạn video ngắn hơn.',
    'ollama_unavailable':'Không kết nối được Ollama. Hãy kiểm tra Ollama đang chạy trên máy.',
    'ollama_generate_failed':'Ollama đã nhận yêu cầu nhưng suy luận thất bại. Xem log của tác vụ để biết lỗi mô hình.',
    'ollama_repeat_limit':'Mô hình lặp nội dung và đã dừng sau một lần thử lại. Hãy chọn đoạn video ngắn hơn.',
    'job_timeout':'Tác vụ vượt giới hạn thời gian xử lý. Hãy thử video ngắn hơn.',
    'worker_failed':'Tiến trình xử lý đã dừng. Kiểm tra tài nguyên và mô hình cục bộ trước khi tạo lại.',
    'no_speech':'Không nhận dạng được lời nói để chạy chế độ văn bản. Hãy chọn video có lời nói rõ.',
    'whisper_missing':'Whisper chưa có trong cache cục bộ. Kiểm tra cấu hình mô hình đã cài.',
    'narration_too_long':'Kịch bản đã duyệt quá dài cho đoạn nguồn. Hãy tạo lại review và rút gọn lời đọc.'}
