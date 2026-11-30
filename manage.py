"""Local administration. No built-in/default administrator password."""
import argparse, getpass, importlib.metadata, os, shutil, subprocess, sys
from db import init, query, execute, now, connection_settings, connect
from werkzeug.security import generate_password_hash

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('command',choices=['init','create-admin','check','download-model','check-db','resume-story'])
    parser.add_argument('job_id', nargs='?')
    args=parser.parse_args()
    if args.command=='resume-story':
        from scheduler import enqueue_saved_story
        if not args.job_id or not enqueue_saved_story(args.job_id):
            parser.error('Expected an eligible failed automatic story or a pending story with a saved script.')
        print(f'Queued story {args.job_id}')
        return
    if args.command!='download-model': init()
    if args.command=='init': print('Database ready. / Co so du lieu san sang.')
    elif args.command=='check-db':
        with connect() as c:
            row=c.execute('SELECT current_database() db, current_user usr, version() version').fetchone()
        print('PostgreSQL connected:',row['db'],'| User:',row['usr'])
        print(row['version'])
        print('Tables initialized. No local database is used.')
    elif args.command=='create-admin':
        import re
        name=input('Admin username (a-z, 0-9, _): ').strip().lower(); email=input('Email: ').strip().lower()
        if not re.fullmatch('[a-z0-9_]{3,30}',name) or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email): sys.exit('Invalid username/email')
        if query('SELECT id FROM users WHERE username=%s OR email=%s',(name,email),True): sys.exit('Account already exists. Choose another username/email.')
        pw=getpass.getpass('Password (10-128 characters): '); confirm=getpass.getpass('Confirm password: ')
        if pw!=confirm or not 10<=len(pw)<=128: sys.exit('Passwords do not match or invalid length.')
        execute("INSERT INTO users(username,email,password,role,created) VALUES(%s,%s,%s,'admin',%s)",(name,email,generate_password_hash(pw),now()))
        print('Admin created. Sign in through /login.')
    elif args.command=='download-model':
        from faster_whisper import WhisperModel
        name=os.getenv('VF_WHISPER_MODEL','base'); print('Downloading/checking model:',name)
        WhisperModel(name,device='cpu',compute_type='int8'); print('Model ready.')
    elif args.command=='check':
        failed=False
        print('Python:',sys.version)
        cfg=connection_settings()
        print('Database: PostgreSQL',cfg['host'],cfg['port'],cfg['dbname'])
        for binary in ('ffmpeg','ffprobe'):
            found=shutil.which(binary); print(binary,found or 'MISSING'); failed|=not bool(found)
        for package in ('Flask','waitress','numpy','opencv-python-headless','scikit-learn','faster-whisper','yt-dlp','psycopg','python-dotenv'):
            try: print(package,importlib.metadata.version(package))
            except importlib.metadata.PackageNotFoundError: print(package,'MISSING'); failed=True
        print('YouTube JavaScript runtime:',shutil.which('deno') or shutil.which('node') or 'MISSING (upload still works)')
        print('Admin accounts:',query("SELECT count(*) n FROM users WHERE role='admin'",one=True)['n'])
        print('Model:',os.getenv('VF_WHISPER_MODEL','base'))
        print('Check does not verify network downloads or model quality.')
        sys.exit(1 if failed else 0)
if __name__=='__main__': main()
