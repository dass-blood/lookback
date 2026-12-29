"""A small client for the GitHub REST API. It only reads."""

import datetime
import http.client
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
TIMEOUT = 30
NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubError(Exception):
    pass


class NotFound(GitHubError):
    pass


def find_token():
    """GITHUB_TOKEN, GH_TOKEN, or what `gh` is logged in with. None is fine too."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        done = subprocess.run([gh, "auth", "token", "--hostname", "github.com"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


class GitHub:
    def __init__(self, repo, token=None):
        self.repo = repo
        self.token = token

    def _open(self, url, token=None):
        request = urllib.request.Request(url, headers={"User-Agent": "lookback"})
        if url.startswith(API + "/"):
            request.add_header("Accept", "application/vnd.github+json")
            request.add_header("X-GitHub-Api-Version", "2022-11-28")
            if token:
                # Not sent along when GitHub redirects to another host.
                request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            return urllib.request.urlopen(request, timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            with e:
                raise self._explain(e, url) from None
        except (OSError, http.client.HTTPException) as e:
            raise GitHubError(f"{url}: {getattr(e, 'reason', None) or e}") from None

    def _explain(self, error, url):
        if error.code in (404, 410):
            return NotFound(f"{url}: not found")
        if error.code == 401:
            return GitHubError("GitHub refused the token")
        try:
            message = json.loads(error.read())["message"]
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            message = error.reason
        limited = error.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in str(message).lower()
        if error.code in (403, 429) and limited:
            reset = error.headers.get("x-ratelimit-reset", "")
            until = f" until {datetime.datetime.fromtimestamp(int(reset)):%H:%M}" if reset.isdigit() else ""
            hint = "" if self.token else ". Set GITHUB_TOKEN or run `gh auth login` for a higher one"
            return GitHubError(f"GitHub rate limit reached{until}{hint}")
        return GitHubError(f"{url}: HTTP {error.code}, {message}")

    def _load(self, url):
        """(decoded body, URL of the next page or None)"""
        with self._open(url, self.token) as response:
            try:
                data = json.load(response)
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise GitHubError(f"{url}: unreadable answer, {e}") from None
            more = NEXT.search(response.headers.get("Link") or "")
        return data, more[1] if more else None

    def get(self, path):
        return self._load(f"{API}/repos/{self.repo}/{path}")[0]

    def pages(self, path):
        """Every item of a list that comes in pages."""
        url = f"{API}/repos/{self.repo}/{path}?per_page=100"
        while url:
            items, url = self._load(url)
            yield from items

    def search(self, query):
        """Every issue that matches. GitHub stops at 1000."""
        query = urllib.parse.urlencode({"q": f"repo:{self.repo} is:issue {query}", "per_page": 100})
        url = f"{API}/search/issues?{query}"
        while url:
            data, url = self._load(url)
            if data["incomplete_results"]:
                raise GitHubError("GitHub gave up on a search before it was complete. Try again.")
            yield from data["items"]

    def download(self, url, path):
        with self._open(url) as response, open(path, "wb") as f:
            try:
                while block := response.read(1 << 20):
                    f.write(block)
            except (OSError, http.client.HTTPException) as e:
                raise GitHubError(f"{url}: {e}") from None
