"""Google OIDC login and fail-closed request protection."""
import os
import secrets
from urllib.parse import urlsplit

from authlib.integrations.flask_client import OAuth
from flask import abort, jsonify, redirect, request, session
from flask_session import Session


def init_auth(app):
    mode = os.getenv('AUTH_MODE', 'google').strip().lower()
    if mode not in ('google', 'disabled'):
        raise ValueError('AUTH_MODE must be google or disabled')
    if mode == 'disabled':
        if os.getenv('APP_ENV', '').lower() != 'local' or os.getenv('VERCEL'):
            raise ValueError('Disabled authentication is only permitted in local mode')
        origin = os.getenv('PUBLIC_ORIGIN', 'http://localhost:5000').rstrip('/')
        _install_protection(app, origin, authenticated=False)
        return

    origin = os.getenv('PUBLIC_ORIGIN', '').rstrip('/')
    app_env = os.getenv('APP_ENV', '').strip().lower()
    parsed = urlsplit(origin)
    local_origin = (
        app_env == 'local'
        and parsed.scheme == 'http'
        and parsed.hostname in ('localhost', '127.0.0.1')
        and not parsed.username and not parsed.password
        and not parsed.path and not parsed.query and not parsed.fragment
    )
    production_origin = (
        parsed.scheme == 'https' and bool(parsed.hostname)
        and not parsed.username and not parsed.password
        and not parsed.path and not parsed.query and not parsed.fragment
    )
    if not (production_origin or local_origin):
        raise ValueError(
            'PUBLIC_ORIGIN must be a public HTTPS origin, or an http://localhost origin in local mode'
        )
    secret = os.getenv('SECRET_KEY', '')
    client_id = os.getenv('GOOGLE_CLIENT_ID', '')
    client_secret = os.getenv('GOOGLE_CLIENT_SECRET', '')
    redis_url = os.getenv('SESSION_REDIS_URL', '')
    if len(secret) < 32 or not client_id or not client_secret:
        raise ValueError('Google auth requires SECRET_KEY (32+ characters) and Google credentials')
    if not redis_url and not local_origin:
        raise ValueError('SESSION_REDIS_URL is required outside local development')
    if redis_url:
        from redis import Redis
        session_redis = Redis.from_url(redis_url)
    else:
        # Local-only fallback to Flask's signed-cookie session; never use in production.
        session_redis = None
    app.config.update(SECRET_KEY=secret, SESSION_USE_SIGNER=True,
                      SESSION_COOKIE_SECURE=not local_origin, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_NAME='session' if local_origin else '__Host-session',
                      SESSION_COOKIE_PATH='/', SESSION_COOKIE_DOMAIN=None,
                      SESSION_PERMANENT=False)
    if session_redis:
        app.config.update(SESSION_TYPE='redis', SESSION_REDIS=session_redis)
        Session(app)
    oauth = OAuth(app)
    google = oauth.register('google', client_id=client_id, client_secret=client_secret,
                            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
                            client_kwargs={'scope': 'openid email profile'})
    _install_protection(app, origin, authenticated=True, google=google)


def _install_protection(app, origin, authenticated, google=None):
    """Install auth routes and fail-closed guards using the configured origin."""

    @app.before_request
    def protect():
        if not authenticated:
            return None
        if request.path in ('/login', '/login.html', '/auth/login', '/auth/callback'):
            return None
        if not session.get('user'):
            if request.path == '/api' or request.path.startswith('/api/'):
                return jsonify(error='authentication_required'), 401
            return redirect('/login')
        if request.method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
            # Never trust proxy-supplied host/proto headers; use the configured public origin.
            if request.headers.get('Origin') != origin:
                abort(403)
        return None

    @app.after_request
    def no_cache(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    if not authenticated:
        return

    @app.get('/auth/login')
    def auth_login():
        session.clear()
        session['oidc_nonce'] = secrets.token_urlsafe(32)
        try:
            return google.authorize_redirect(origin + '/auth/callback', nonce=session['oidc_nonce'])
        except Exception:
            app.logger.exception('Could not start Google sign-in')
            session.clear()
            return redirect('/login?error=1')

    @app.get('/auth/callback')
    def auth_callback():
        nonce = session.get('oidc_nonce')
        if not nonce:
            app.logger.warning('OAuth callback missing session nonce; restart sign-in')
            return redirect('/login?error=1')
        try:
            # Authlib validates the OAuth state and verifies the ID-token signature and claims.
            token = google.authorize_access_token()
            claims = google.parse_id_token(token, nonce=nonce)
            if not claims or not claims.get('sub'):
                raise ValueError('Invalid identity')
            subject = claims['sub']
        except Exception as exc:
            app.logger.warning('Google OAuth callback failed (%s)', type(exc).__name__)
            session.clear()
            return redirect('/login?error=1')
        regenerate = getattr(app.session_interface, 'regenerate', None)
        if regenerate:
            regenerate(session)
        session.clear()
        session['user'] = subject
        return redirect('/')

    @app.post('/auth/logout')
    def auth_logout():
        session.clear()
        return redirect('/login')
