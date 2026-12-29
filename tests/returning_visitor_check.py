"""
Pre-deploy browser check: do pages keep their styling for a RETURNING visitor?

Run before deploying any change to security headers, the service worker, or the
CDN files a page loads:

    python tests/returning_visitor_check.py

It starts the app on a throwaway database, opens the portal login so the service
worker takes control, then reloads the public pages and every role's dashboard.
It fails (exit code 1) if any file fails to load, a page throws a script error,
or Tailwind is missing. A first-time visit does not show this class of problem,
which is how it reached production in December 2026.

Needs: pip install playwright, plus Chrome or Edge installed (or
`playwright install chromium`). Needs internet access for the CDN files.
Not collected by pytest (the file name does not start with test_).
"""
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
PORT = int(os.environ.get('CHECK_PORT', '5055'))
BASE = f'http://127.0.0.1:{PORT}'
ROLES = ['CEO', 'MANAGER', 'ACCOUNTANT', 'PA', 'REALTOR', 'INVESTOR']
PUBLIC_PAGES = ['/admin/login', '/', '/about', '/contact', '/faq', '/hostels/detail', '/signup']
PASSWORD = 'check-pass-123'


def start_app():
    workdir = tempfile.mkdtemp(prefix='brightwave-visitor-check-')
    db_path = os.path.join(workdir, 'check.db').replace('\\', '/')
    os.environ.setdefault('SECRET_KEY', 'returning-visitor-check-only')
    os.environ['DATABASE_URL'] = 'sqlite:///' + db_path
    os.chdir(ROOT)
    sys.path.insert(0, ROOT)

    from werkzeug.security import generate_password_hash
    from werkzeug.serving import make_server
    import app as m

    m.app.config['SESSION_COOKIE_SECURE'] = False  # plain http on localhost
    m.limiter.enabled = False

    with m.app.app_context():
        m.db.create_all()
        m.ensure_runtime_state()
        for role in ROLES:
            user = m.Admin(username='check_' + role.lower(), email=f'check_{role.lower()}@example.com',
                           password_hash=generate_password_hash(PASSWORD), role=role,
                           secondary_roles=[], is_active=True)
            m.db.session.add(user)
            m.db.session.commit()
            if role != 'CEO':
                contract = m.get_or_create_contract_for_role(user, role)
                contract.status = 'completed'
                contract.popup_shown = True
                m.db.session.commit()

    server = make_server('127.0.0.1', PORT, m.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def launch(playwright):
    last_error = None
    for channel in ('chrome', 'msedge', None):
        try:
            return playwright.chromium.launch(channel=channel) if channel else playwright.chromium.launch()
        except Exception as exc:  # try the next installed browser
            last_error = exc
    raise last_error


def run_checks():
    from playwright.sync_api import sync_playwright
    failures = 0
    with sync_playwright() as p:
        browser = launch(p)
        for role in ROLES:
            ctx = browser.new_context(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            page = ctx.new_page()
            issues = []
            page.on('requestfailed', lambda r: issues.append(f'failed to load {r.url[:100]} ({r.failure})'))
            page.on('pageerror', lambda e: issues.append(f'script error: {str(e)[:140]}'))

            # First visit registers the service worker; wait until it is in control.
            page.goto(BASE + '/admin/login', wait_until='networkidle')
            page.evaluate("navigator.serviceWorker.ready.then(() => new Promise(r => setTimeout(r, 800)))")
            login = ctx.request.post(BASE + '/admin/login', headers={'Content-Type': 'application/json'},
                                     data=json.dumps({'username': 'check_' + role.lower(), 'password': PASSWORD}))
            if login.status != 200:
                issues.append(f'login failed with status {login.status}')

            for path in (PUBLIC_PAGES if role == 'CEO' else []) + ['/admin/dashboard']:
                del issues[:]
                page.goto(BASE + path, wait_until='networkidle', timeout=60000)
                page.wait_for_timeout(1500)
                if not page.evaluate("!!navigator.serviceWorker.controller"):
                    issues.append('service worker is not in control, so this was not a returning-visitor load')
                if not page.evaluate("typeof tailwind !== 'undefined'"):
                    issues.append('Tailwind did not load, the page is unstyled')
                found = sorted(set(issues))
                failures += 1 if found else 0
                print(f"{'FAIL' if found else 'ok  '}  {role:10} {path}")
                for line in found:
                    print('        ' + line)
            ctx.close()
        browser.close()
    return failures


if __name__ == '__main__':
    server = start_app()
    try:
        failed = run_checks()
    finally:
        server.shutdown()
    print(f'\n{failed} page(s) with problems' if failed else '\nAll pages keep their styling for a returning visitor.')
    sys.exit(1 if failed else 0)
