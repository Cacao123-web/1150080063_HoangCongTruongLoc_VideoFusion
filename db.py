"""PostgreSQL-only storage. No local database fallback. All dates use TIMESTAMPTZ."""
import json
import os
from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env', override=False)
DATA = Path(os.environ.get('VF_DATA_DIR', ROOT / 'data')).resolve()
DATA.mkdir(parents=True, exist_ok=True)

def now(): return datetime.now(timezone.utc)

def connection_settings():
    settings = dict(host=os.getenv('PGHOST','localhost'),port=int(os.getenv('PGPORT','5432')),
                    dbname=os.getenv('PGDATABASE','videofusion'),user=os.getenv('PGUSER','postgres'),
                    connect_timeout=10,application_name='VideoFusion',options='-c timezone=UTC')
    if 'PGPASSWORD' in os.environ: settings['password']=os.environ['PGPASSWORD']
    return settings

@contextmanager
def connect():
    with psycopg.connect(**connection_settings(), row_factory=dict_row) as connection:
        yield connection

def query(sql, params=(), one=False):
    with connect() as c:
        # None avoids interpreting literal percent signs in non-parameterized SQL.
        rows=c.execute(sql,params if params else None).fetchall()
    return (rows[0] if rows else None) if one else rows

def execute(sql, params=()):
    with connect() as c:
        cursor=c.execute(sql,params if params else None)
        if cursor.description:
            row=cursor.fetchone()
            return row['id'] if row else None
        return None

def init():
    with connect() as c:
        # Serialize schema initialization between CLI/web instances.
        c.execute("SET LOCAL lock_timeout TO '2s'")
        c.execute('SELECT pg_advisory_xact_lock(76291342)')
        c.execute((ROOT/'schema.sql').read_text(encoding='utf-8'))
    backfill_story_languages()

def backfill_story_languages():
    # Older story jobs record their language in the owner-private report.
    rows = query("""SELECT id, report FROM jobs WHERE mode='review_story'
                 AND deleted=0 AND state IN ('awaiting_review','done','failed')
                 AND output_language IS NULL AND report IS NOT NULL""")
    updates = []
    for row in rows:
        try:
            path = Path(row['report']).resolve()
            if not path.is_relative_to(DATA / 'jobs' / row['id']):
                continue
            report = json.loads(path.read_text(encoding='utf-8'))
            language = (report.get('ai') or {}).get('language')
        except (OSError, ValueError, AttributeError):
            continue
        if language in ('vi', 'en'):
            updates.append((language,row['id'],row['report']))
    if updates:
        with connect() as c:
            c.cursor().executemany(
                'UPDATE jobs SET output_language=%s WHERE id=%s AND report=%s AND output_language IS NULL',
                updates,
            )


def audit(actor, action, detail=''):
    execute('INSERT INTO audit(actor,action,detail,created) VALUES(%s,%s,%s,%s)',(actor,action,detail,now()))
