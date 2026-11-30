"""Password recovery backed by PostgreSQL and a dedicated SMTP executor."""
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.headerregistry import Address
from email.message import EmailMessage
from threading import BoundedSemaphore

from flask import flash, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from db import connect, now, query


COOLDOWN = 60
CODE_LIFETIME = timedelta(minutes=5)
GRANT_LIFETIME = timedelta(minutes=5)
REQUEST_LIFETIME = timedelta(hours=1)
EMAIL_PATTERN = r'[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+\.[^\s@\x00-\x1f\x7f]+'
NOTICE = ('Nếu email này đã được đăng ký, bạn sẽ nhận được mã xác nhận.',
          'If this email is registered, you will receive a verification code.')
INVALID = ('Mã không đúng, đã hết hạn hoặc không còn hiệu lực.',
           'The code is incorrect, expired, or no longer valid.')
RESTART = ('Yêu cầu không còn hiệu lực. Hãy bắt đầu lại.',
           'This request is no longer valid. Please start again.')


def valid_password(password):
    return 10 <= len(password) <= 128


def send_code(recipient, code, language):
    host = os.getenv('VF_SMTP_HOST', '').strip()
    sender = os.getenv('VF_SMTP_FROM', '').strip()
    mode = os.getenv('VF_SMTP_TLS', 'starttls').lower()
    username = os.getenv('VF_SMTP_USERNAME', '')
    password = os.getenv('VF_SMTP_PASSWORD', '')
    if (not host or not sender
            or mode not in ('starttls', 'ssl') or bool(username) != bool(password)):
        raise ValueError('Invalid SMTP configuration')
    port = int(os.getenv('VF_SMTP_PORT', '465' if mode == 'ssl' else '587'))
    message = EmailMessage()
    message['From'] = Address(display_name='VideoFusion', addr_spec=sender)
    message['To'] = Address(addr_spec=recipient)
    if language == 'en':
        message['Subject'] = 'VideoFusion password reset code'
        message.set_content(f'Your VideoFusion verification code is {code}.\n'
                            'It expires in 5 minutes. Ignore this email if you did not request it.')
    else:
        message['Subject'] = 'Mã đặt lại mật khẩu VideoFusion'
        message.set_content(f'Mã xác nhận VideoFusion của bạn là {code}.\n'
                            'Mã hết hạn sau 5 phút. Hãy bỏ qua thư này nếu bạn không yêu cầu.')
    context = ssl.create_default_context()
    if mode == 'ssl':
        smtp = smtplib.SMTP_SSL(host, port, timeout=8, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=8)
    # A failed QUIT after DATA was accepted does not undo acceptance.
    try:
        if mode == 'starttls':
            smtp.starttls(context=context)
        if username:
            smtp.login(username, password)
        smtp.send_message(message, from_addr=sender, to_addrs=[recipient])
    finally:
        smtp.close()


def digest(secret, purpose, *parts):
    payload = '\0'.join((purpose, *parts)).encode()
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def reserve_send(c, scopes):
    # Serialize each rate bucket across web processes; sort for stable lock ordering.
    for key, _ in sorted(scopes):
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 20734))', (key,))
    current = now()
    for key, limit in scopes:
        stats = c.execute("""
            SELECT count(*) AS count, max(created) AS latest FROM password_reset_sends
            WHERE scope=%s AND created > %s
        """, (key, current - REQUEST_LIFETIME)).fetchone()
        if stats['count'] >= limit:
            return None
        if limit == 3 and stats['latest'] and current - stats['latest'] < timedelta(seconds=COOLDOWN):
            return None
    c.cursor().executemany('INSERT INTO password_reset_sends(scope, created) VALUES(%s, %s)',
                           [(key, current) for key, _ in scopes])
    return current


def locked_request(c, ident, account_id, *, changing_password):
    # Password changes serialize on the account. OTP checks only lock the request.
    account = None
    if account_id is not None:
        lock = ' FOR UPDATE' if changing_password else ''
        account = c.execute('SELECT * FROM users WHERE id=%s' + lock, (account_id,)).fetchone()
    reset = c.execute('SELECT * FROM password_resets WHERE id=%s FOR UPDATE', (ident,)).fetchone()
    if not reset or reset['deadline'] <= now():
        return None, None
    eligible = (account and account['email'] == reset['email']
                and account['session_version'] == reset['account_version'])
    return reset, account if eligible else None


def register_password_reset(app, t):
    secret = app.secret_key.encode() if isinstance(app.secret_key, str) else app.secret_key
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='vf-smtp')
    slots = BoundedSemaphore(8)

    def deliver(ident, account_id, requested, language):
        if account_id is None:
            slots.release()
            return
        try:
            with connect() as c:
                # Keep the recipient and account version stable while handing off to SMTP.
                account = c.execute('SELECT email, session_version FROM users WHERE id=%s FOR NO KEY UPDATE',
                                    (account_id,)).fetchone()
                reset = c.execute('SELECT * FROM password_resets WHERE id=%s', (ident,)).fetchone()
                if (not account or not reset or reset['deadline'] <= now()
                        or reset['email'] != account['email']
                        or reset['account_version'] != account['session_version']
                        or reset['send_requested'] != requested
                        or reset['attempts'] >= 5 or reset['grant_digest']):
                    return
                while True:
                    code = f'{secrets.randbelow(1_000_000):06d}'
                    code_digest = digest(secret, 'otp', ident, code)
                    if code_digest != reset['code_digest']:
                        break
                send_code(account['email'], code, language)
                c.execute("""UPDATE password_resets SET code_digest=%s, code_expires=%s
                    WHERE id=%s AND send_requested=%s AND attempts < 5 AND grant_digest IS NULL""",
                    (code_digest, now() + CODE_LIFETIME, ident, requested))
        except (OSError, ValueError, smtplib.SMTPException):
            app.logger.warning('VideoFusion password recovery SMTP delivery failed.')
        except Exception:
            app.logger.error('VideoFusion password recovery delivery could not be completed.')
        finally:
            slots.release()

    def dispatch(reset):
        # Test clients can use the same delivery transaction deterministically.
        if not slots.acquire(blocking=False):
            app.logger.warning('VideoFusion password recovery SMTP capacity reached.')
            return
        args = reset['id'], reset['account_id'], reset['send_requested'], session.get('lang', 'vi')
        if app.testing:
            deliver(*args)
        else:
            try:
                executor.submit(deliver, *args)
            except RuntimeError:
                slots.release()
                app.logger.warning('VideoFusion password recovery SMTP worker unavailable.')

    def schedule(email, reset=None):
        ip = request.remote_addr or 'local'
        scopes = [(digest(secret, 'email-limit', email), 3),
                  (digest(secret, 'ip-limit', ip), 10)]
        with connect() as c:
            # Bounded pruning leaves active transactions alone.
            c.execute("""DELETE FROM password_resets WHERE id IN (
                SELECT id FROM password_resets WHERE deadline <= %s
                LIMIT 100 FOR UPDATE SKIP LOCKED)""", (now(),))
            c.execute("""DELETE FROM password_reset_sends WHERE id IN (
                SELECT id FROM password_reset_sends WHERE created <= %s
                LIMIT 200 FOR UPDATE SKIP LOCKED)""", (now() - REQUEST_LIFETIME,))
            timestamp = reserve_send(c, scopes)
            if timestamp is None:
                return None
            if not reset:
                account = c.execute('SELECT id, session_version FROM users WHERE email=%s',
                                    (email,)).fetchone()
                reset = c.execute("""INSERT INTO password_resets
                    (id, email, account_id, account_version, deadline, send_requested)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
                    (secrets.token_urlsafe(32), email, account['id'] if account else None,
                     account['session_version'] if account else None,
                     timestamp + REQUEST_LIFETIME, timestamp)).fetchone()
            else:
                reset = c.execute("""UPDATE password_resets SET send_requested=%s
                    WHERE id=%s AND deadline > %s AND attempts < 5 AND grant_digest IS NULL
                    RETURNING *""", (timestamp, reset['id'], now())).fetchone()
        if reset:
            dispatch(reset)
            return reset['id']

    def grant_valid(reset):
        grant = session.get('reset_grant')
        return (grant and reset['grant_digest'] and reset['grant_expires'] > now()
                and hmac.compare_digest(reset['grant_digest'],
                                        digest(secret, 'grant', reset['id'], grant)))

    @app.route('/forgot-password', methods=['GET', 'POST'])
    def forgot_password():
        if request.method == 'POST':
            email = request.form.get('email', '').strip().lower()
            if len(email) > 200 or not re.fullmatch(EMAIL_PATTERN, email):
                flash(t('Hãy nhập địa chỉ email hợp lệ.', 'Enter a valid email address.'), 'error')
            else:
                ident = schedule(email)
                flash(t(*NOTICE))
                if ident:
                    session.pop('reset_grant', None)
                    session['reset_id'] = ident
                    return redirect(url_for('verify_reset'))
                return redirect(url_for('forgot_password'))
        return render_template('password_reset.html', step='email')

    @app.route('/forgot-password/verify', methods=['GET', 'POST'])
    @app.route('/forgot-password/new', methods=['GET', 'POST'], endpoint='new_password')
    def verify_reset():
        ident = session.get('reset_id', '')
        reset = query('SELECT * FROM password_resets WHERE id=%s AND deadline > %s',
                      (ident, now()), one=True)
        if not reset:
            flash(t(*RESTART), 'error')
            return redirect(url_for('forgot_password'))
        new_password = request.endpoint == 'new_password'
        if bool(grant_valid(reset)) != new_password:
            return redirect(url_for('new_password' if grant_valid(reset) else 'verify_reset'))
        if request.method == 'POST':
            if not new_password and reset['attempts'] < 5 and request.form.get('action') == 'resend':
                schedule(reset['email'], reset)
                flash(t(*NOTICE))
                return redirect(url_for('verify_reset'))
            if new_password:
                password = request.form.get('password', '')
                if not valid_password(password) or password != request.form.get('confirm'):
                    flash(t('Hai mật khẩu phải khớp và có từ 10 đến 128 ký tự.',
                            'Passwords must match and contain 10 to 128 characters.'), 'error')
                    return redirect(url_for('new_password'))
            with connect() as c:
                locked, account = locked_request(c, ident, reset['account_id'],
                                                 changing_password=new_password)
                if new_password and locked and account and grant_valid(locked):
                    c.execute('UPDATE users SET password=%s, session_version=session_version+1 WHERE id=%s',
                              (generate_password_hash(password), account['id']))
                    c.execute('DELETE FROM password_resets WHERE account_id=%s', (account['id'],))
                    c.execute("INSERT INTO audit(actor, action, created) VALUES(%s, 'password_reset', %s)",
                              (account['id'], now()))
                elif new_password:
                    flash(t(*RESTART), 'error')
                    return redirect(url_for('forgot_password'))
                elif locked and locked['attempts'] < 5 and not locked['grant_digest']:
                    code = request.form.get('code', '')
                    if (account and re.fullmatch(r'[0-9]{6}', code) and locked['code_digest']
                            and locked['code_expires'] > now() and hmac.compare_digest(
                                locked['code_digest'], digest(secret, 'otp', ident, code))):
                        grant = secrets.token_urlsafe(32)
                        c.execute("""UPDATE password_resets
                            SET grant_digest=%s, grant_expires=%s, code_digest=NULL, code_expires=NULL
                            WHERE id=%s""",
                            (digest(secret, 'grant', ident, grant), now() + GRANT_LIFETIME, ident))
                        session['reset_grant'] = grant
                        return redirect(url_for('new_password'))
                    c.execute('UPDATE password_resets SET attempts=attempts+1 WHERE id=%s', (ident,))
            if new_password:
                language = session.get('lang', 'vi')
                session.clear()
                session['lang'] = language
                flash(t('Đã đổi mật khẩu. Hãy đăng nhập bằng mật khẩu mới.',
                        'Password reset. Sign in with your new password.'))
                return redirect(url_for('signin'))
            flash(t(*INVALID), 'error')
            return redirect(url_for('verify_reset'))
        wait = max(0, COOLDOWN - int((now() - reset['send_requested']).total_seconds()))
        return render_template('password_reset.html', step='password' if new_password else 'code',
                               wait=wait, exhausted=reset['attempts'] >= 5)
