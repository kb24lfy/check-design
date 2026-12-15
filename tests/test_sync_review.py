import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/check-design/scripts'))
import sync_review as review

SOURCE = review.standards.config_read(review.SOURCE)
SHA = 'a' * 40


def archive(sha=SHA, overrides=None):
    stream = io.BytesIO()
    files = {str(p.relative_to(ROOT).as_posix()): p.read_bytes()
             for folder in ('skills/check-design', 'standards')
             for p in (ROOT / folder).rglob('*') if p.is_file()}
    files.update(overrides or {})
    with zipfile.ZipFile(stream, 'w') as out:
        out.comment = sha.encode()
        for path, data in files.items():
            if data is not None:
                out.writestr(f'check-design-{sha}/{path}', data)
    return stream.getvalue()


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / 'round'
        self.urls = []

    def reader(self, sha=SHA, payload=None):
        def read(url):
            self.urls.append(url)
            if url.startswith('https://api.github.com/repos/kb24lfy/check-design/git/ref/heads/main?check='):
                return json.dumps({'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': sha}}).encode()
            self.assertEqual(url, 'https://codeload.github.com/kb24lfy/check-design/zip/' + sha)
            return archive(sha) if payload is None else payload
        return read

    def test_two_requests_and_offline_resume(self):
        result = review.sync(self.output, SOURCE, self.reader())
        self.assertEqual(result['commit'], result['standards_commit'])
        self.assertFalse(list(self.output.rglob('*.py')))
        self.assertEqual(len(self.urls), 2)
        self.assertEqual(result, review.sync(self.output, SOURCE, self.fail, resume=True))
        with self.assertRaises(review.FetchError):
            review.sync(self.output, SOURCE, self.fail)

    def test_next_round_gets_new_template_and_preserves_first(self):
        review.sync(self.output, SOURCE, self.reader())
        path = 'references/report-template.md'
        sha = 'b' * 40
        payload = archive(sha, {review.PREFIX + path: b'updated'})
        other = self.output.with_name('next')
        result = review.sync(other, SOURCE, self.reader(sha, payload))
        self.assertEqual(result['standards_commit'], sha)
        self.assertEqual((other / 'instructions' / path).read_bytes(), b'updated')
        self.assertNotEqual((self.output / 'instructions' / path).read_bytes(), b'updated')
        self.assertEqual(len(self.urls), 4)
        self.assertNotEqual(self.urls[0], self.urls[2])

    def test_wrong_branch_stops_before_download(self):
        with self.assertRaises(review.FetchError):
            review.sync(self.output, SOURCE, lambda url: b'{"ref":"refs/heads/other"}')
        self.assertFalse(self.output.exists())

    def test_reject_changed_rules_or_instructions(self):
        review.sync(self.output, SOURCE, self.reader())
        for path in ['instructions/SKILL.md', 'rules/standards/clear.md']:
            file = self.output / path
            original = file.read_bytes()
            file.write_bytes(b'changed')
            with self.assertRaises(review.FetchError):
                review.sync(self.output, SOURCE, self.fail, resume=True)
            file.write_bytes(original)

    def test_bad_download_never_publishes_partial_snapshot(self):
        for data in [archive('b' * 40), archive(overrides={'standards/clear.md': b'changed'}),
                     archive(overrides={review.PREFIX + 'references/report-template.md': None}),
                     archive(overrides={review.PREFIX + 'references/../../escape.md': b'oops'})]:
            with self.assertRaises(review.FetchError):
                review.sync(self.output, SOURCE, self.reader(payload=data))
            self.assertEqual(list(self.output.parent.iterdir()), [])

    def test_network_error_no_fallback(self):
        def offline(url):
            raise review.FetchError('offline')
        with self.assertRaises(review.FetchError):
            review.sync(self.output, SOURCE, offline)
        self.assertFalse(self.output.exists())

    def test_instructions_only_cannot_resume_as_full_review(self):
        review.sync(self.output, SOURCE, self.reader(), instructions_only=True)
        self.assertFalse((self.output / 'rules').exists())
        with self.assertRaises(review.FetchError):
            review.sync(self.output, SOURCE, self.fail, resume=True)

    def test_custom_standards_source_cannot_supply_instructions(self):
        def read(url):
            if '/repos/other/rules/' not in url:
                return self.reader()(url)
            if '/commits/' in url:
                return json.dumps({'sha': 'c' * 40}).encode()
            path = url.split('/contents/')[1].split('?')[0]
            self.assertTrue(path.startswith('standards/'))
            return (ROOT / path).read_bytes()
        result = review.sync(self.output, dict(SOURCE, owner='other', repo='rules'), read)
        self.assertEqual(result['commit'], SHA)
        self.assertEqual(result['standards_commit'], 'c' * 40)
