import atexit, logging, os, socket, threading
from app import create_app
from scheduler import start_scheduler
from waitress import serve

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
    # A dedicated localhost socket prevents two schedulers operating on this local database.
    lock=socket.socket()
    if os.name == 'nt':
        lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try: lock.bind(('127.0.0.1',int(os.getenv('VF_LOCK_PORT','8766'))))
    except OSError: raise SystemExit('VideoFusion is already running (or lock port 8766 is busy). Close the other instance.')
    app=create_app()
    stop=threading.Event()
    health={}
    app.extensions['queue_health']=health
    thread=start_scheduler(stop,health)
    def shutdown(): stop.set(); thread.join(timeout=25); lock.close()
    atexit.register(shutdown)
    host=os.getenv('VF_HOST','127.0.0.1'); port=int(os.getenv('VF_PORT','8000'))
    print(f'VideoFusion: http://{host}:{port}  | Ctrl+C to stop',flush=True)
    try: serve(app,host=host,port=port,threads=6,max_request_body_size=app.config['MAX_CONTENT_LENGTH'])
    except KeyboardInterrupt: pass
    finally: shutdown()
if __name__=='__main__': main()
