"""로그인 · 가입 신청 · 관리자 승인.

사용자 정보는 MariaDB/MySQL에 저장합니다(d:\\app\\qwen31 의 인증 로직을 옮긴 것).
AUTH_ENABLED=0 이면 로그인 없이 누구나 쓸 수 있습니다.

관리자 계정 만들기:
    docker compose exec chat python auth.py create-admin <아이디>
"""
import argparse
import hashlib
import hmac
import html
import os
import secrets
from datetime import datetime, timedelta, timezone
from getpass import getpass
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parent
ENABLED = os.environ.get('AUTH_ENABLED', '0').strip().lower() not in ('0', 'false', 'no', 'off', '')
DATABASE_URL = os.environ.get('AUTH_DATABASE_URL', '')
DATABASE_NAME = os.environ.get('AUTH_DATABASE_NAME', 'qwen3')
SESSION_COOKIE = 'qwen_session'
SESSION_TTL = timedelta(days=int(os.environ.get('AUTH_SESSION_DAYS', '14')))
PASSWORD_HASH_ITERATIONS = 260_000
LOGIN_MAX_FAILURES = 8
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)
SIGNUP_MAX_PER_HOUR = 5
MAX_FORM_BYTES = 16_384
# HTTPS(리버스 프록시) 뒤에서만 1로 켜세요. http 에서 켜면 브라우저가 쿠키를 저장하지 않습니다.
COOKIE_SECURE = os.environ.get('QWEN_COOKIE_SECURE', '0').strip().lower() in ('1', 'true', 'yes', 'on')
TRUST_PROXY = os.environ.get('QWEN_TRUST_PROXY', '0').strip() == '1'

# 로그인하지 않아도 열리는 경로
PUBLIC_PATHS = {'/login', '/signup', '/favicon.ico'}


# ---------- DB ----------

def database_config():
    parsed = urlsplit(DATABASE_URL)
    if parsed.scheme not in ('mysql+pymysql', 'mysql', 'mariadb') or not parsed.hostname or not parsed.username:
        raise RuntimeError('AUTH_DATABASE_URL 이 없거나 형식이 올바르지 않습니다. 예: mysql+pymysql://user:pass@host:3306')
    return {
        'host': parsed.hostname,
        'port': parsed.port or 3306,
        'user': unquote(parsed.username),
        'password': unquote(parsed.password or ''),
    }


def connect(database=DATABASE_NAME):
    import pymysql  # AUTH_ENABLED=0 일 때는 설치돼 있지 않아도 되게 늦게 불러옵니다.

    args = {
        **database_config(),
        'charset': 'utf8mb4',
        'cursorclass': pymysql.cursors.DictCursor,
        'connect_timeout': 10,
        'read_timeout': 30,
        'write_timeout': 30,
        'autocommit': False,
    }
    if database is not None:
        args['database'] = database
    return pymysql.connect(**args)


def initialize_database():
    if not DATABASE_NAME.replace('_', '').isalnum():
        raise RuntimeError('AUTH_DATABASE_NAME 에는 영문·숫자·밑줄만 쓸 수 있습니다.')
    connection = connect(database=None)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f'CREATE DATABASE IF NOT EXISTS `{DATABASE_NAME}` '
                'CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci'
            )
        connection.commit()
    finally:
        connection.close()

    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    login_id VARCHAR(64) NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at DATETIME NOT NULL,
                    last_login_at DATETIME NULL,
                    is_active TINYINT(1) NOT NULL DEFAULT 1,
                    role VARCHAR(16) NOT NULL DEFAULT 'user',
                    approval_status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    reviewed_by BIGINT UNSIGNED NULL,
                    reviewed_at DATETIME NULL,
                    PRIMARY KEY (id),
                    UNIQUE KEY uq_users_login_id (login_id),
                    KEY ix_users_approval_status (approval_status, role)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS login_events (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    user_id BIGINT UNSIGNED NULL,
                    login_id VARCHAR(64) NOT NULL,
                    action VARCHAR(24) NOT NULL,
                    success TINYINT(1) NOT NULL,
                    attempted_at DATETIME NOT NULL,
                    ip_address VARCHAR(45) NULL,
                    user_agent VARCHAR(512) NULL,
                    PRIMARY KEY (id),
                    KEY ix_login_events_user_time (user_id, attempted_at),
                    KEY ix_login_events_rate_limit (ip_address, login_id, action, attempted_at),
                    CONSTRAINT fk_login_events_user
                        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS approval_events (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    user_id BIGINT UNSIGNED NOT NULL,
                    admin_user_id BIGINT UNSIGNED NOT NULL,
                    action VARCHAR(16) NOT NULL,
                    created_at DATETIME NOT NULL,
                    ip_address VARCHAR(45) NULL,
                    user_agent VARCHAR(512) NULL,
                    PRIMARY KEY (id),
                    KEY ix_approval_events_user_time (user_id, created_at),
                    KEY ix_approval_events_admin_time (admin_user_id, created_at),
                    CONSTRAINT fk_approval_events_user
                        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
                    CONSTRAINT fk_approval_events_admin
                        FOREIGN KEY (admin_user_id) REFERENCES users (id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash CHAR(64) NOT NULL,
                    user_id BIGINT UNSIGNED NOT NULL,
                    created_at DATETIME NOT NULL,
                    expires_at DATETIME NOT NULL,
                    PRIMARY KEY (token_hash),
                    KEY ix_auth_sessions_user (user_id),
                    KEY ix_auth_sessions_expiry (expires_at),
                    CONSTRAINT fk_auth_sessions_user
                        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)
            # 만료된 세션은 기동할 때 정리합니다.
            cursor.execute('DELETE FROM auth_sessions WHERE expires_at <= UTC_TIMESTAMP()')
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# ---------- 비밀번호 · 세션 ----------

def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), PASSWORD_HASH_ITERATIONS).hex()
    return f'pbkdf2_sha256${PASSWORD_HASH_ITERATIONS}${salt}${digest}'


def verify_password(password, stored_hash):
    parts = (stored_hash or '').split('$')
    if len(parts) != 4 or parts[0] != 'pbkdf2_sha256':
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    if not 100_000 <= iterations <= 1_000_000:
        return False
    candidate = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), parts[2].encode('ascii'), iterations).hex()
    return hmac.compare_digest(candidate, parts[3])


# 없는 아이디로 로그인해도 같은 시간이 걸리도록 비교용 해시를 하나 둡니다.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def normalize_login_id(login_id):
    return login_id.strip().casefold()


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def token_hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def client_ip(handler):
    remote = handler.client_address[0] if handler.client_address else None
    if TRUST_PROXY:
        forwarded = handler.headers.get('X-Forwarded-For', '').split(',', 1)[0].strip()
        if forwarded:
            return forwarded[:45]
    return remote[:45] if remote else None


def user_agent(handler):
    return handler.headers.get('User-Agent', '')[:512]


def session_token(handler):
    cookie = SimpleCookie()
    try:
        cookie.load(handler.headers.get('Cookie', ''))
    except Exception:
        return None
    morsel = cookie.get(SESSION_COOKIE)
    return morsel.value if morsel is not None and morsel.value else None


def cookie_header(token, max_age):
    cookie = SimpleCookie()
    cookie[SESSION_COOKIE] = token
    cookie[SESSION_COOKIE]['path'] = '/'
    cookie[SESSION_COOKIE]['httponly'] = True
    cookie[SESSION_COOKIE]['samesite'] = 'Lax'
    cookie[SESSION_COOKIE]['max-age'] = max_age
    if COOKIE_SECURE:
        cookie[SESSION_COOKIE]['secure'] = True
    return {'Set-Cookie': cookie[SESSION_COOKIE].OutputString()}


def current_user(handler):
    """승인된 활성 사용자면 {id, login_id, role}, 아니면 None."""
    if not ENABLED:
        return {'id': None, 'login_id': '', 'role': 'admin'}
    token = session_token(handler)
    if not token:
        return None
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT users.id, users.login_id, users.role
                FROM auth_sessions
                JOIN users ON users.id = auth_sessions.user_id
                WHERE auth_sessions.token_hash = %s
                  AND auth_sessions.expires_at > UTC_TIMESTAMP()
                  AND users.is_active = 1
                  AND users.approval_status = 'approved'
            """, (token_hash(token),))
            return cursor.fetchone()
    finally:
        connection.close()


def record_event(handler, login_id, action, success, user_id=None, connection=None):
    own = connection is None
    connection = connection or connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO login_events
                    (user_id, login_id, action, success, attempted_at, ip_address, user_agent)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (user_id, login_id[:64], action, int(success), now_utc(), client_ip(handler), user_agent(handler)))
        if own:
            connection.commit()
    except Exception:
        if own:
            connection.rollback()
        raise
    finally:
        if own:
            connection.close()


# ---------- 응답 도우미 ----------

def send(handler, status, body=b'', content_type='text/html; charset=utf-8', headers=None):
    handler.send_response(status)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Cache-Control', 'no-store')
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(body)


def redirect(handler, location, headers=None):
    send(handler, 303, headers={**(headers or {}), 'Location': location}, content_type='text/plain; charset=utf-8')


def render(handler, status, template, **values):
    page = (ROOT / template).read_text(encoding='utf-8')
    for key, value in values.items():
        page = page.replace('{{' + key + '}}', value)
    send(handler, status, page.encode('utf-8'))


def message_block(css, text, role='alert'):
    return f'<p class="{css}" role="{role}">{html.escape(text)}</p>' if text else ''


def read_form(handler, max_fields):
    try:
        length = int(handler.headers.get('Content-Length', '0'))
    except ValueError:
        return None
    if not 0 <= length <= MAX_FORM_BYTES:
        return None
    try:
        return parse_qs(handler.rfile.read(length).decode('utf-8'), keep_blank_values=True, max_num_fields=max_fields)
    except (UnicodeDecodeError, ValueError):
        return None


def field(form, name):
    return (form.get(name) or [''])[0]


# ---------- 화면 ----------

def login_page(handler, status=200, error='', login_id='', notice=''):
    render(handler, status, 'login.html', ERROR=message_block('error', error),
           NOTICE=message_block('notice', notice, 'status'), LOGIN_ID=html.escape(login_id, quote=True))


def signup_page(handler, status=200, error='', login_id=''):
    render(handler, status, 'signup.html', ERROR=message_block('error', error),
           LOGIN_ID=html.escape(login_id, quote=True))


def show_login(handler):
    query = parse_qs(urlsplit(handler.path).query)
    notice = '가입 신청을 접수했습니다. 관리자 승인 후 로그인할 수 있습니다.' if query.get('registered') == ['1'] else ''
    login_page(handler, notice=notice)


def login(handler):
    form = read_form(handler, 4)
    if form is None:
        login_page(handler, 400, '로그인 요청 형식이 올바르지 않습니다.')
        return
    login_id = normalize_login_id(field(form, 'login_id'))[:64]
    password = field(form, 'password')
    if not login_id or len(password.encode('utf-8')) > 1024:
        record_event(handler, login_id or '(empty)', 'login_failed', False)
        login_page(handler, 401, '아이디 또는 비밀번호가 올바르지 않습니다.', login_id)
        return

    ip_address = client_ip(handler)
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*) AS failures FROM login_events
                WHERE action = 'login_failed' AND success = 0 AND login_id = %s
                  AND ip_address <=> %s AND attempted_at >= %s
            """, (login_id, ip_address, now_utc() - LOGIN_FAILURE_WINDOW))
            if cursor.fetchone()['failures'] >= LOGIN_MAX_FAILURES:
                record_event(handler, login_id, 'rate_limited', False, connection=connection)
                connection.commit()
                login_page(handler, 429, '로그인 시도가 많습니다. 잠시 후 다시 시도해 주세요.', login_id)
                return
            cursor.execute('SELECT id, password_hash, is_active, role, approval_status FROM users WHERE login_id = %s', (login_id,))
            user = cursor.fetchone()

        valid = verify_password(password, user['password_hash'] if user else DUMMY_PASSWORD_HASH)
        if not user or not user['is_active'] or not valid:
            record_event(handler, login_id, 'login_failed', False, user['id'] if user else None, connection)
            connection.commit()
            login_page(handler, 401, '아이디 또는 비밀번호가 올바르지 않습니다.', login_id)
            return

        if user['approval_status'] != 'approved':
            pending = user['approval_status'] == 'pending'
            record_event(handler, login_id, 'login_pending' if pending else 'login_rejected', False, user['id'], connection)
            connection.commit()
            login_page(handler, 403, '가입 신청이 관리자 승인 대기 중입니다.' if pending
                       else '관리자가 가입 신청을 승인하지 않았습니다.', login_id)
            return

        token = secrets.token_urlsafe(32)
        with connection.cursor() as cursor:
            cursor.execute('UPDATE users SET last_login_at = %s WHERE id = %s', (now_utc(), user['id']))
            cursor.execute("""
                INSERT INTO auth_sessions (token_hash, user_id, created_at, expires_at)
                VALUES (%s, %s, %s, %s)
            """, (token_hash(token), user['id'], now_utc(), now_utc() + SESSION_TTL))
        record_event(handler, login_id, 'login_success', True, user['id'], connection)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    redirect(handler, '/', cookie_header(token, int(SESSION_TTL.total_seconds())))


def signup(handler):
    form = read_form(handler, 5)
    if form is None:
        signup_page(handler, 400, '가입 요청 형식이 올바르지 않습니다.')
        return
    login_id = normalize_login_id(field(form, 'login_id'))[:64]
    password = field(form, 'password')
    password_confirm = field(form, 'password_confirm')

    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*) AS attempts FROM login_events
                WHERE action IN ('signup', 'signup_failed', 'signup_rate_limited')
                  AND ip_address <=> %s AND attempted_at >= %s
            """, (client_ip(handler), now_utc() - timedelta(hours=1)))
            if cursor.fetchone()['attempts'] >= SIGNUP_MAX_PER_HOUR:
                record_event(handler, login_id or '(empty)', 'signup_rate_limited', False, connection=connection)
                connection.commit()
                signup_page(handler, 429, '가입 신청이 많습니다. 잠시 후 다시 시도해 주세요.', login_id)
                return
    finally:
        connection.close()

    error = ''
    if len(login_id) < 3 or any(char.isspace() for char in login_id):
        error = '아이디는 공백 없이 3~64자로 입력해 주세요.'
    elif password != password_confirm:
        error = '비밀번호가 서로 일치하지 않습니다.'
    elif len(password) < 12 or len(password.encode('utf-8')) > 1024:
        error = '비밀번호는 12자 이상이어야 합니다.'
    if error:
        record_event(handler, login_id or '(empty)', 'signup_failed', False)
        signup_page(handler, 400, error, login_id)
        return

    try:
        user_id = create_user(login_id, password)
    except ValueError:
        record_event(handler, login_id, 'signup_failed', False)
        signup_page(handler, 400, '이 아이디를 사용할 수 없습니다. 다른 아이디를 선택해 주세요.', login_id)
        return
    record_event(handler, login_id, 'signup', True, user_id)
    redirect(handler, '/login?registered=1')


def logout(handler, user):
    token = session_token(handler)
    if ENABLED and token:
        connection = connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute('DELETE FROM auth_sessions WHERE token_hash = %s', (token_hash(token),))
            if user:
                record_event(handler, user['login_id'], 'logout', True, user['id'], connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
    redirect(handler, '/login' if ENABLED else '/', cookie_header('', 0))


def create_user(login_id, password, role='user', approval_status='pending'):
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO users (login_id, password_hash, created_at, role, approval_status)
                VALUES (%s, %s, %s, %s, %s)
            """, (login_id, hash_password(password), now_utc(), role, approval_status))
            user_id = cursor.lastrowid
        connection.commit()
        return user_id
    except Exception as error:
        connection.rollback()
        if getattr(error, 'args', None) and error.args[0] == 1062:  # 중복 아이디
            raise ValueError('duplicate') from error
        raise
    finally:
        connection.close()


# ---------- 관리자 ----------

def admin_page(handler, admin):
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT id, login_id, created_at FROM users
                WHERE approval_status = 'pending' AND role = 'user'
                ORDER BY created_at, id
            """)
            pending = cursor.fetchall()
            cursor.execute("""
                SELECT login_id, role, last_login_at FROM users
                WHERE approval_status = 'approved' AND is_active = 1
                ORDER BY role, login_id
            """)
            approved = cursor.fetchall()
    finally:
        connection.close()

    rows = []
    for user in pending:
        user_id = int(user['id'])
        rows.append(f"""
          <article class="user">
            <div class="details"><strong>{html.escape(user['login_id'])}</strong>
              <span class="muted">가입 신청 {user['created_at']:%Y-%m-%d %H:%M} UTC</span></div>
            <div class="actions">
              <form method="post" action="/admin/approve"><input type="hidden" name="user_id" value="{user_id}"><button class="approve" type="submit">승인</button></form>
              <form method="post" action="/admin/reject"><input type="hidden" name="user_id" value="{user_id}"><button class="reject" type="submit">거부</button></form>
            </div>
          </article>""")
    pending_html = ''.join(rows) or '<p class="muted">승인 대기 중인 가입 신청이 없습니다.</p>'

    members = []
    for user in approved:
        last = f"{user['last_login_at']:%Y-%m-%d %H:%M} UTC" if user['last_login_at'] else '로그인 기록 없음'
        badge = '<span class="badge">관리자</span>' if user['role'] == 'admin' else ''
        members.append(f'<li><strong>{html.escape(user["login_id"])}</strong>{badge}<span class="muted">{last}</span></li>')
    members_html = '<ul class="members">' + ''.join(members) + '</ul>' if members else '<p class="muted">승인된 사용자가 없습니다.</p>'

    render(handler, 200, 'admin.html', ADMIN_ID=html.escape(admin['login_id']),
           PENDING_COUNT=str(len(pending)), PENDING_USERS=pending_html, MEMBERS=members_html)


def admin_decision(handler, admin, action):
    form = read_form(handler, 3)
    try:
        target_id = int(field(form or {}, 'user_id'))
    except ValueError:
        target_id = 0
    if target_id < 1:
        send(handler, 400, '잘못된 가입 신청입니다.'.encode('utf-8'), 'text/plain; charset=utf-8')
        return
    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                UPDATE users SET approval_status = %s, reviewed_by = %s, reviewed_at = %s
                WHERE id = %s AND approval_status = 'pending' AND role = 'user'
            """, ('approved' if action == 'approve' else 'rejected', admin['id'], now_utc(), target_id))
            if cursor.rowcount == 1:
                cursor.execute("""
                    INSERT INTO approval_events (user_id, admin_user_id, action, created_at, ip_address, user_agent)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (target_id, admin['id'], action, now_utc(), client_ip(handler), user_agent(handler)))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    redirect(handler, '/admin')


# ---------- 명령줄 ----------

def create_admin_interactive(login_id):
    normalized = normalize_login_id(login_id)
    if not normalized or len(normalized) > 64 or any(char.isspace() for char in normalized):
        raise SystemExit('아이디는 공백 없이 1~64자여야 합니다.')
    first = getpass('비밀번호 (12자 이상): ')
    second = getpass('비밀번호 확인: ')
    if first != second:
        raise SystemExit('비밀번호가 서로 다릅니다.')
    if len(first) < 12 or len(first.encode('utf-8')) > 1024:
        raise SystemExit('비밀번호는 12자 이상이어야 합니다.')

    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM users WHERE login_id = %s', (normalized,))
            existing = cursor.fetchone()
            if existing:
                user_id = existing['id']
                cursor.execute("""
                    UPDATE users SET password_hash = %s, role = 'admin', approval_status = 'approved',
                        is_active = 1, reviewed_by = NULL, reviewed_at = %s
                    WHERE id = %s
                """, (hash_password(first), now_utc(), user_id))
                cursor.execute('DELETE FROM auth_sessions WHERE user_id = %s', (user_id,))
                action = 'admin_promote'
            else:
                cursor.execute("""
                    INSERT INTO users (login_id, password_hash, created_at, role, approval_status)
                    VALUES (%s, %s, %s, 'admin', 'approved')
                """, (normalized, hash_password(first), now_utc()))
                user_id = cursor.lastrowid
                action = 'admin_create'
            cursor.execute("""
                INSERT INTO approval_events (user_id, admin_user_id, action, created_at, ip_address, user_agent)
                VALUES (%s, %s, %s, %s, 'local-cli', 'local-cli')
            """, (user_id, user_id, action, now_utc()))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"관리자 계정 '{normalized}' 준비 완료 (id={user_id}).")


def main(argv=None):
    parser = argparse.ArgumentParser(description='Qwen 계정 관리')
    parser.add_argument('command', choices=('init-db', 'create-admin'))
    parser.add_argument('login_id', nargs='?')
    args = parser.parse_args(argv)
    initialize_database()
    if args.command == 'init-db':
        print(f"데이터베이스 '{DATABASE_NAME}'와 인증 테이블이 준비되었습니다.")
    elif not args.login_id:
        parser.error('create-admin 에는 아이디가 필요합니다.')
    else:
        create_admin_interactive(args.login_id)


if __name__ == '__main__':
    main()
