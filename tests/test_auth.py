import sys
import types
import unittest
from unittest.mock import patch

# Authlib, Redis, and Flask-Session are mocked so these tests never call external services.
sys.modules.setdefault('authlib', types.ModuleType('authlib'))
sys.modules.setdefault('authlib.integrations', types.ModuleType('authlib.integrations'))
client_module = types.ModuleType('authlib.integrations.flask_client')
client_module.OAuth = object
sys.modules.setdefault('authlib.integrations.flask_client', client_module)
session_module = types.ModuleType('flask_session')
session_module.Session = object
sys.modules.setdefault('flask_session', session_module)

from flask import Flask, session
from app.auth import _install_protection, init_auth


class GoogleStub:
    def authorize_redirect(self, uri, nonce):
        self.nonce = nonce
        return 'redirect to provider', 302

    def authorize_access_token(self):
        if self.bad_state:
            raise ValueError('state mismatch')
        return {'id_token': 'mock'}

    def parse_id_token(self, token, nonce):
        if self.bad_nonce or nonce != self.nonce:
            raise ValueError('nonce mismatch')
        return {'sub': 'google-subject'}

    bad_state = False
    bad_nonce = False


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'test-secret'
        self.google = GoogleStub()
        _install_protection(self.app, 'https://example.test', True, self.google)
        # Production Flask-Session supplies regenerate; use a stub in this isolated test.
        self.app.session_interface.regenerate = lambda sess: None
        self.app.add_url_rule('/api/v1/test', 'api_test', lambda: 'ok', methods=['GET', 'POST'])
        self.app.add_url_rule('/', 'index', lambda: 'page')
        self.app.add_url_rule('/src/a.js', 'asset', lambda: 'asset')
        self.client = self.app.test_client()

    def login(self):
        self.client.get('/auth/login')
        return self.client.get('/auth/callback?state=mock&code=mock')

    def test_guard_all_paths(self):
        self.assertEqual(self.client.get('/api/v1/test').status_code, 401)
        self.assertEqual(self.client.get('/').status_code, 302)
        self.assertEqual(self.client.get('/src/a.js').status_code, 302)
        self.assertEqual(self.client.get('/docs/').status_code, 302)

    def test_login_csrf_logout(self):
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.get('/api/v1/test').status_code, 200)
        self.assertEqual(self.client.post('/api/v1/test').status_code, 403)
        self.assertEqual(self.client.post('/api/v1/test', headers={'Origin': 'https://evil.test'}).status_code, 403)
        self.assertEqual(self.client.post('/api/v1/test', headers={'Origin': 'https://example.test'}).status_code, 200)
        self.assertEqual(self.client.post('/auth/logout', headers={'Origin': 'https://example.test'}).status_code, 302)
        self.assertEqual(self.client.post('/auth/logout', headers={'Origin': 'https://example.test'}).location, '/login')
        self.assertEqual(self.client.get('/api/v1/test').status_code, 401)
        self.assertEqual(self.client.get('/').location, '/login')

    def test_bad_state_and_nonce(self):
        for field in ('bad_state', 'bad_nonce'):
            setattr(self.google, field, True)
            response = self.login()
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, '/login?error=1')
            self.assertEqual(self.client.get('/api/v1/test').status_code, 401)
            setattr(self.google, field, False)
        response = self.client.get('/auth/callback')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/login?error=1')

    def test_local_oauth_configuration(self):
        credentials = {'AUTH_MODE': 'google', 'APP_ENV': 'local',
                       'PUBLIC_ORIGIN': 'http://localhost:5000',
                       'SECRET_KEY': 's' * 32, 'GOOGLE_CLIENT_ID': 'client',
                       'GOOGLE_CLIENT_SECRET': 'secret'}
        class OAuthStub:
            def __init__(self, app):
                pass
            def register(self, *args, **kwargs):
                return GoogleStub()
        with patch.dict('os.environ', credentials, clear=True), patch('app.auth.OAuth', OAuthStub):
            app = Flask(__name__)
            init_auth(app)
            self.assertFalse(app.config['SESSION_COOKIE_SECURE'])
            self.assertEqual(app.config['SESSION_COOKIE_NAME'], 'session')
            self.assertEqual(app.test_client().get('/auth/login').status_code, 302)
            self.assertEqual(app.test_client().get('/api/test').status_code, 401)
        for origin, environment in [('http://example.com', 'local'),
                                    ('http://localhost:5000', 'production'),
                                    ('http://localhost.evil.test', 'local')]:
            with self.subTest(origin=origin, environment=environment):
                with patch.dict('os.environ', {**credentials, 'PUBLIC_ORIGIN': origin,
                                               'APP_ENV': environment}, clear=True):
                    with self.assertRaises(ValueError):
                        init_auth(Flask(__name__))
        with patch.dict('os.environ', {**credentials, 'APP_ENV': 'production',
                                       'PUBLIC_ORIGIN': 'https://example.test'}, clear=True):
            with self.assertRaises(ValueError):
                init_auth(Flask(__name__))

    def test_fail_closed_configuration(self):
        with patch.dict('os.environ', {'AUTH_MODE': 'disabled', 'APP_ENV': 'production'}, clear=True):
            with self.assertRaises(ValueError):
                init_auth(Flask(__name__))
        with patch.dict('os.environ', {'AUTH_MODE': 'disabled', 'APP_ENV': 'local', 'VERCEL': '1'}, clear=True):
            with self.assertRaises(ValueError):
                init_auth(Flask(__name__))
        with patch.dict('os.environ', {}, clear=True):
            with self.assertRaises(ValueError):
                init_auth(Flask(__name__))


if __name__ == '__main__':
    unittest.main()
