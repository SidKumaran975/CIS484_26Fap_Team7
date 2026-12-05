"""Exercise the student HTML response without importing database-backed services."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OfflinePortalTests(unittest.TestCase):
    def home(self, port, user):
        tree = ast.parse((ROOT/'speech-to-text'/'app.py').read_text(encoding='utf-8'))
        home = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'home')
        home.decorator_list = []
        module = ast.Module(body=[home], type_ignores=[])
        namespace = {
            'Request': object,
            'APP_DIR': ROOT/'speech-to-text',
            'FACULTY_PORT': port,
            'current_portal_user': lambda request: user,
            'faculty_portal_url': lambda request, path='/': f'http://localhost:{port}{path}',
            'HTMLResponse': lambda content, **kw: SimpleNamespace(content=content, **kw),
            'RedirectResponse': lambda url, **kw: SimpleNamespace(url=url, **kw),
        }
        exec(compile(module, '<home route>', 'exec'), namespace)
        return namespace['home'](object())

    def test_html_supplies_configured_port_and_disables_caching(self):
        for port in (8001, 8401, 8499):
            response = self.home(port, {'role': 'student'})
            self.assertIn(f'<meta name="faculty-port" content="{port}">', response.content)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertNotIn('${location.hostname}:8001', response.content)
            self.assertNotIn('${location.hostname}:8401', response.content)

    def test_existing_auth_redirects_keep_the_configured_faculty_port(self):
        self.assertEqual(self.home(8401, None).url, 'http://localhost:8401/login')
        self.assertEqual(self.home(8401, {'role': 'faculty'}).url, 'http://localhost:8401/')


if __name__ == '__main__':
    unittest.main()
