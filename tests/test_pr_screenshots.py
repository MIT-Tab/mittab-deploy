"""Keep local review captures out of deployed checkouts."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ScreenshotTests(unittest.TestCase):
    def test_pr_screenshots_stay_local(self):
        subprocess.run(
            ['git', 'check-ignore', '-q', '--no-index', '.pr-screenshots/desktop.png'],
            cwd=ROOT, check=True,
        )
        # The retired workflow saved captures in per-branch folders under docs/img.
        paths = subprocess.check_output(
            ['git', 'ls-files', '--', '.pr-screenshots/', 'docs/pr-images/', 'docs/img/*/*.png'],
            cwd=ROOT, text=True,
        )
        for path in paths.splitlines():
            with self.subTest(path=path):
                self.assertTrue(path.startswith('docs/img/'), 'Attach review images to the PR')
                linked = subprocess.run(
                    ['git', 'grep', '--cached', '-qF', '-e', path[len('docs/'):],
                     '--', '*.md', '*.rst', '*.html'],
                    cwd=ROOT,
                )
                self.assertEqual(linked.returncode, 0, 'Link this image in docs or attach it to the PR')
