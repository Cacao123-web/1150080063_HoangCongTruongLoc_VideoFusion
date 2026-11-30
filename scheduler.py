"""Single local queue. Cancellation kills the worker AND FFmpeg children before cleanup."""
import logging
import json
import os, signal, subprocess, sys, threading, time, shutil
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from db import ROOT, DATA, query, execute, connect, now

def stop_process(p):
    if p.poll() is not None: return
    if os.name=='nt': subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'],capture_output=True)
    else:
        try: os.killpg(p.pid,signal.SIGKILL)
        except ProcessLookupError: pass
    p.wait(timeout=20)

def sweep():
    # Only after no worker is running; tombstones preserve audit history.
    for j in query('SELECT id FROM jobs WHERE deleted=1'):
        shutil.rmtree(DATA/'jobs'/j['id'],ignore_errors=True)
    for v in query('SELECT id FROM videos WHERE deleted=1'):
        shutil.rmtree(DATA/'videos'/v['id'],ignore_errors=True)
        for j in query('SELECT id FROM jobs WHERE video_id=%s',(v['id'],)):
            shutil.rmtree(DATA/'jobs'/j['id'],ignore_errors=True)

log = logging.getLogger(__name__)


def enqueue_saved_story(ident):
    """Explicit operator request for one pending story. The worker validates and fits it."""
    from duration import validate_target
    with connect() as c:
        row = c.execute("""SELECT j.target,j.draft,j.state,j.auto_render,v.duration FROM jobs j JOIN videos v ON v.id=j.video_id
            JOIN users u ON u.id=v.owner WHERE j.id=%s AND j.mode='review_story'
            AND j.state IN ('awaiting_review','failed') AND j.cancel=0 AND j.deleted=0
            AND v.deleted=0 AND v.path IS NOT NULL AND u.active=1 FOR UPDATE OF j""",
            (ident,)).fetchone()
        if not row:
            return False
        if row['state'] == 'failed' and row['auto_render'] and not row['draft']:
            try:
                validate_target(row['target'], row['duration'])
            except (TypeError, ValueError):
                return False
            c.execute("""UPDATE jobs SET state='queued',stage='queued',progress=0,started=NULL,
                finished=NULL,error=NULL,elapsed=NULL,review_scripts=NULL WHERE id=%s""", (ident,))
            return True
        try:
            checkpoint = DATA/'jobs'/ident/'analysis.json'
            report = json.loads(checkpoint.read_text(encoding='utf-8'))
            validate_target(row['target'], report['source_duration'])
            if not report['draft_story'] or not report['ai']['chapters'] or not report['ai']['language']:
                return False
            action = {'resume_draft': True, 'saved_edits': row['draft']}
        except (OSError, ValueError, KeyError, TypeError):
            return False
        c.execute("""UPDATE jobs SET state='queued',stage='queued',progress=0,started=NULL,
            finished=NULL,error=NULL,output_language=%s,report=%s,elapsed=%s,auto_render=TRUE,review_scripts=%s
            WHERE id=%s""", (report['ai']['language'], str(checkpoint), report.get('analysis_elapsed'),
                             Jsonb(action), ident))
        return True


def claim_next():
    with connect() as c:
        row = c.execute("""SELECT j.id FROM jobs j JOIN videos v ON v.id=j.video_id JOIN users u ON u.id=v.owner
            WHERE j.state='queued' AND j.cancel=0 AND j.deleted=0 AND v.deleted=0 AND (u.active=1 OR j.batch_id IS NOT NULL)
            ORDER BY j.created,j.queue_order LIMIT 1 FOR UPDATE OF j SKIP LOCKED""").fetchone()
        if row:
            c.execute("UPDATE jobs SET state='running',started=%s,stage='starting' WHERE id=%s",(now(),row['id']))
        return row


def run_job(ident, stop, heartbeat):
    folder = DATA/'jobs'/ident
    folder.mkdir(parents=True,exist_ok=True)
    options = {'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=='nt' else {'start_new_session':True}
    outcome = None
    with (folder/'worker.log').open('ab') as output:
        worker = subprocess.Popen([sys.executable,str(ROOT/'worker.py'),ident],stdout=output,stderr=output,**options)
        log.info('Video job %s started (PID %s)', ident, worker.pid)
        deadline = time.monotonic() + int(os.getenv('VF_JOB_TIMEOUT','14400'))
        try:
            while worker.poll() is None:
                heartbeat()
                try:
                    row = query('SELECT cancel,deleted FROM jobs WHERE id=%s',(ident,),True)
                except OperationalError:
                    if stop.is_set() or time.monotonic() > deadline:
                        raise
                    stop.wait(1)
                    continue
                if stop.is_set() or not row or row['cancel'] or row['deleted']:
                    outcome = 'cancelled'
                    break
                if time.monotonic() > deadline:
                    outcome = 'job_timeout'
                    break
                stop.wait(.5)
        finally:
            while worker.poll() is None:
                try:
                    stop_process(worker)
                except (OSError, subprocess.TimeoutExpired):
                    log.exception('Waiting for worker %s to stop', ident)
                    time.sleep(1)
    if outcome == 'job_timeout':
        execute("UPDATE jobs SET state='failed',error='job_timeout',finished=%s WHERE id=%s AND state='running'",(now(),ident))
    elif outcome == 'cancelled':
        execute("""UPDATE jobs SET state='cancelled',stage='cancelled',finished=%s WHERE id=%s
                   AND state IN ('running','awaiting_review')""",(now(),ident))


def run_evaluation(task, stop):
    from experiment_evaluation import ACTIVE, EVALUATION_TIMEOUT_SECONDS
    batch, revision = task['batch_id'], task['revision']
    options = {'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=='nt' else {'start_new_session':True}
    deadline = time.monotonic() + EVALUATION_TIMEOUT_SECONDS
    worker = None
    try:
        worker = subprocess.Popen([sys.executable, str(ROOT/'experiment_evaluation.py'), batch, str(revision)],
                                  **options)
        log.info('Evaluation %s revision %s started (PID %s)', batch, revision, worker.pid)
        while worker.poll() is None and time.monotonic() < deadline and not stop.is_set():
            stop.wait(.5)
    finally:
        if worker is not None and worker.poll() is None:
            stop_process(worker)
        execute("""UPDATE experiment_evaluations SET state='failed',error=%s,updated=%s
                   WHERE batch_id=%s AND revision=%s AND state=ANY(%s)""",
                ('interrupted' if stop.is_set() else 'evaluation_timeout' if time.monotonic() >= deadline else 'evaluation_failed',
                 now(), batch, revision, list(ACTIVE[1:])))

def start_scheduler(stop, health=None):
    health = {} if health is None else health

    def heartbeat():
        health['heartbeat'] = time.monotonic()

    initialized = threading.Event()

    def evaluation_loop():
        from experiment_evaluation import claim as claim_evaluation

        while not stop.is_set():
            if not initialized.wait(.5) or stop.is_set():
                continue
            try:
                task = claim_evaluation()
                if task:
                    run_evaluation(task, stop)
                else:
                    stop.wait(1)
            except Exception:
                log.exception('Evaluation queue iteration failed; retrying')
                stop.wait(2)

    def loop():
        from gemini_ai import cleanup_uploads
        pending = None
        cleanup_at = 0
        while not stop.is_set():
            try:
                heartbeat()
                if not initialized.is_set():
                    execute("UPDATE jobs SET state='failed',stage='failed',error='server_restarted',finished=%s WHERE state='running'",(now(),))
                    execute("UPDATE experiment_evaluations SET state='failed',error='interrupted',revision=revision+1 WHERE state IN ('preparing','generating','scoring')")
                    initialized.set()
                if pending:
                    (DATA/'jobs'/pending/'gemini-input.mp4').unlink(missing_ok=True)
                    cleanup_at = 0
                    execute("""UPDATE jobs SET state='cancelled',stage='cancelled',finished=%s WHERE id=%s
                        AND state IN ('running','awaiting_review') AND (cancel=1 OR deleted=1)""",(now(),pending))
                    execute("UPDATE jobs SET state='failed',error='worker_failed',finished=%s WHERE id=%s AND state='running'",(now(),pending))
                    pending = None
                if time.monotonic() >= cleanup_at:
                    cleanup_uploads(DATA/'gemini-uploads')
                    cleanup_at = time.monotonic() + 60
                execute("""UPDATE jobs SET state='cancelled',stage='cancelled',finished=%s
                    WHERE state IN ('queued','awaiting_review') AND (cancel=1 OR deleted=1)""",(now(),))
                sweep()
                row = claim_next()
                health['retrying'] = False
                if not row:
                    stop.wait(1)
                    continue
                pending = row['id']
                run_job(pending, stop, heartbeat)
            except Exception:
                health['retrying'] = True
                log.exception('Queue iteration failed; retrying')
                stop.wait(2)
    def supervise():
        evaluation_thread = threading.Thread(target=evaluation_loop, name='vf-evaluation', daemon=True)
        evaluation_thread.start()
        try:
            loop()
        finally:
            stop.set()
            evaluation_thread.join()

    thread = threading.Thread(target=supervise,name='vf-queue',daemon=True)
    thread.start()
    return thread
