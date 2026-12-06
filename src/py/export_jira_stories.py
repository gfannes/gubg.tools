#!/usr/bin/env python3
"""Export accessible Jira Cloud stories as OUTPUT/SPACE/KEY.md.

Install: python3 -m pip install 'markdownify>=1.2,<2'
Set JIRA_URL, JIRA_EMAIL and JIRA_API_TOKEN, then run:
    python3 export_jira_stories.py ./stories

Jira's API still calls spaces 'projects'. Existing matching files are replaced;
other files are left untouched. Exports titles, links, status and descriptions,
not comments or attachment binaries. Markdown conversion is not lossless.
"""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen


class ExportError(Exception):
    """An actionable export failure."""


class JiraClient:
    def __init__(self, base_url, email, token):
        self.base_url = base_url.rstrip('/')
        credentials = base64.b64encode(f'{email}:{token}'.encode()).decode('ascii')
        self.headers = {'Authorization': f'Basic {credentials}', 'Accept': 'application/json'}

    def get(self, path, params=None):
        url = f'{self.base_url}/rest/api/3/{path}'
        if params:
            url += '?' + urlencode(params)
        for attempt in range(5):
            try:
                with urlopen(Request(url, headers=self.headers), timeout=60) as response:
                    return json.load(response)
            except HTTPError as exc:
                status = exc.code
                retry_after = exc.headers.get('Retry-After', '')
                exc.close()
                if (status == 429 or 500 <= status < 600) and attempt < 4:
                    delay = float(retry_after) if retry_after.isdigit() else 2 ** attempt
                    print(f'Jira HTTP {status}; retrying in {delay:g}s...', file=sys.stderr)
                    time.sleep(delay)
                    continue
                hints = {401: 'Check your email and API token.',
                         403: 'Check account permissions and token scopes.'}
                raise ExportError(f'Jira HTTP {status}. {hints.get(status, "Request failed.")}') from exc
            except (URLError, TimeoutError) as exc:
                raise ExportError(f'Cannot reach Jira: {exc}') from exc
            except (ValueError, UnicodeError) as exc:
                raise ExportError('Jira returned invalid JSON.') from exc

    def stories(self, issue_type):
        # Escape user-provided issue type as a JQL string literal.
        escaped = issue_type.replace('\\', '\\\\').replace('"', '\\"')
        params = {'jql': f'issuetype = "{escaped}" ORDER BY key ASC',
                  'fields': 'summary,description,project,status',
                  'expand': 'renderedFields', 'maxResults': 100}
        seen_tokens = set()
        while True:
            page = self.get('search/jql', params)
            if not isinstance(page, dict) or not isinstance(page.get('issues'), list):
                raise ExportError('Unexpected Jira search response: missing issues list.')
            yield from page['issues']
            if page.get('isLast') is True:
                return
            token = page.get('nextPageToken')
            if not token:
                if page.get('isLast') is False:
                    raise ExportError('Jira reported more results but omitted the page token.')
                return
            if token in seen_tokens:
                raise ExportError('Jira repeated a pagination token; export stopped.')
            seen_tokens.add(token)
            params['nextPageToken'] = token


def markdown_text(text):
    """Escape metadata so Jira titles/statuses cannot inject Markdown structure."""
    text = ' '.join(str(text).split())
    return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', text)


def safe_component(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]*', value):
        raise ExportError(f'Unsafe or missing Jira key: {value!r}')
    return value


def export_story(client, issue, output, convert):
    fields = issue['fields']
    key = safe_component(issue['key'])
    space = safe_component(fields['project']['key'])
    description = fields.get('description')
    html = (issue.get('renderedFields') or {}).get('description')
    if description is not None and html is None:
        # Some search responses omit rendered fields; fetch the individual issue.
        detail = client.get(f'issue/{quote(key, safe="")}',
                            {'fields': 'description', 'expand': 'renderedFields'})
        html = (detail.get('renderedFields') or {}).get('description')
        if html is None:
            raise ExportError(f'{key}: Jira did not return a rendered description.')
    body = convert(html or '', heading_style='ATX', bullets='-',
                   table_infer_header=True).strip()
    title = markdown_text(fields.get('summary') or key)
    status = markdown_text((fields.get('status') or {}).get('name') or 'Unknown')
    content = (f'# {title}\n\n'
               f'**Key:** [{key}]({client.base_url}/browse/{quote(key, safe="")})\n'
               f'**Status:** {status}\n\n{body}\n')
    folder = output / space
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'{key.replace("-", "")}.md'
    # Do not follow existing symlinks out of the selected destination.
    if folder.is_symlink() or path.is_symlink():
        raise ExportError(f'Refusing to write through a symlink: {path}')
    path.write_text(content, encoding='utf-8')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output', type=Path, help='Destination directory')
    parser.add_argument('--url', default=os.environ.get('JIRA_URL'),
                        help='Jira Cloud site URL (or JIRA_URL)')
    parser.add_argument('--email', default=os.environ.get('JIRA_EMAIL'),
                        help='Atlassian account email (or JIRA_EMAIL)')
    parser.add_argument('--issue-type', default='Story',
                        help='Story issue type name if renamed/localized (default: Story)')
    args = parser.parse_args(argv)
    token = os.environ.get('JIRA_API_TOKEN')
    if not args.url or not args.email or not token:
        parser.error('Set JIRA_URL, JIRA_EMAIL and JIRA_API_TOKEN (or use --url/--email).')
    parsed = urlsplit(args.url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ('', '/')):
        parser.error('--url must be an HTTPS Jira Cloud site URL without a path or credentials.')
    try:
        from markdownify import markdownify
    except ImportError:
        parser.exit(1, "Install dependency: python3 -m pip install 'markdownify>=1.2,<2'\n")
    count = 0
    try:
        output = args.output.expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True)
        client = JiraClient(args.url, args.email, token)
        for issue in client.stories(args.issue_type):
            path = export_story(client, issue, output, markdownify)
            count += 1
            print(path)
    except (ExportError, OSError, KeyError, TypeError) as exc:
        print(f'Export failed after {count} stories: {exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f'Export interrupted after {count} stories.', file=sys.stderr)
        return 130
    print(f'Exported {count} stories to {output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
