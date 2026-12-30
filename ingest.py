#!/usr/bin/env python3
"""Build the Sable AI-usage datasets from the logs on this Mac.

Reads Claude Code transcripts, Codex session logs, Antigravity and Gemini CLI conversations, git history and GitHub
(through `gh`), and writes one JSON file of row objects per dashboard dataset to ./out. Python 3.8+, standard library only.

    python3 ingest.py

A "task" is a GitHub PR where one exists. Work committed straight to main is
grouped by the issue its commit message names, else by the commit itself.
Replies on a feature branch belong to that branch's PR. Replies on main belong
to the next commit or PR command in the same session (within 4 hours), or the
one just before (within 30 minutes); anything else counts as unattributed.
"""
import glob
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from functools import lru_cache
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from statistics import median
from urllib.parse import unquote

HOME = os.path.expanduser('~')
REPO = os.environ.get('SABLE_REPO', os.path.join(HOME, 'code', 'tattoo-app'))
REPO_SLUG = 'Pritesh1980/sable'
# Every project's transcripts. Each reply is booked to the project its session ran in.
CLAUDE_DIR = os.environ.get('CLAUDE_PROJECTS', os.path.join(HOME, '.claude', 'projects'))
CODEX_DIRS = [os.path.join(HOME, '.codex', 'sessions'), os.path.join(HOME, '.codex', 'archived_sessions')]
# Antigravity: the agy CLI first, then the IDE. Each keeps conversations/<id>.db.
ANTIGRAVITY_DIRS = [os.path.join(HOME, '.gemini', 'antigravity-cli'), os.path.join(HOME, '.gemini', 'antigravity')]
OPENCODE_DIR = os.path.join(os.environ.get('XDG_DATA_HOME') or os.path.join(HOME, '.local', 'share'), 'opencode')
GEMINI_CLI_DIR = os.path.join(HOME, '.gemini', 'tmp')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'out')
# Claude Code sessions that ran in the cloud, so their logs never reach this Mac: per-day
# token counts imported by hand (see README, "Cloud sessions").
CLOUD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cloud', 'claude-cloud-sessions.json')
# Folders the agy logs name for each conversation, kept because those logs get pruned.
FOLDERS_FILE = os.path.join(OUT, 'antigravity_folders.json')
# Every opencode call seen so far (counts and project names, no text): deleting a session in opencode deletes its
# calls, and the ledger should keep them.
OPENCODE_FILE = os.path.join(OUT, 'opencode_calls.json')
SINCE = '2026-05-01'

# Claude API list prices, USD per million tokens: (input, output, cache read).
# Cache writes cost 1.25x input for a 5-minute entry and 2x for a 1-hour entry.
# Source: platform.claude.com/docs/en/about-claude/pricing. A Claude model missing here counts as $0, so add new ones.
PRICES_AS_OF = '2026-12-26'
PRICES = {
    'claude-fable-5-2': (8.0, 40.0, 0.20),
    'claude-haiku-5-5': (0.10, 0.50, 0.01),
    'claude-opus-5-6': (4.0, 20.0, 0.20),
    'claude-opus-5-5': (4.0, 20.0, 0.20),
    'claude-opus-5': (5.0, 25.0, 0.50),
    'claude-opus-4-8': (5.0, 25.0, 0.50),
    'claude-sonnet-5-6': (2.0, 10.0, 0.10),
    'claude-sonnet-5-5': (2.0, 10.0, 0.10),
    'claude-sonnet-5': (2.0, 10.0, 0.20),
    'claude-haiku-4-5': (1.0, 5.0, 0.10),
}
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0

# GPT and Gemini have no prices here from their makers' own price lists, so these are estimates gathered from the web
# on EST_PRICES_AS_OF (official announcements where found, price trackers otherwise; they disagree in places).
# USD per million tokens: input, output, cached input. Today's rate; EST_CHANGES holds earlier rates where known.
# The README's "Estimated GPT and Gemini costs" section says where each came from.
EST_PRICES_AS_OF = '2026-11-24'
EST_PRICES = {
    'gpt-5.5': (5.0, 30.0, 0.50),
    'gpt-5.6-sol': (5.0, 30.0, 0.50),
    'gpt-5.6-terra': (2.0, 12.0, 0.20),
    'gpt-5.6-luna': (0.20, 1.20, 0.02),
    'gpt-6-sol': (2.0, 10.0, 0.20),
    'gpt-6-astra': (10.0, 50.0, 1.00),
    'gpt-6.1-sol': (2.0, 10.0, 0.10),
    'gpt-6.2-sol': (2.0, 10.0, 0.10),
    'gpt-6.2-astra': (8.0, 40.0, 0.40),
    'gemini-4-argon': (4.0, 20.0, 0.20),
    'gemini-4-hydrogen': (1.50, 7.50, 0.075),
    'gemini-4-neon': (3.0, 15.0, 0.15),
    'gemini-3.1-pro': (2.0, 12.0, 0.20),
    'gemini-flash': (1.50, 7.50, 0.15),  # every Flash model, at Gemini 3.6 Flash's list rate
}
# Rates that changed: the day the rate above took effect, and the rate on every day before it.
EST_CHANGES = {
    'gemini-4-argon': ('2026-12-01', (2.0, 10.0, 0.10)),  # Google ended the introductory rate on 30 November
}

KINDS = ('input', 'cw5', 'cw1h', 'cache_read', 'output', 'thinking')
MAIN_BRANCHES = ('', 'main', 'master', 'HEAD', None)
AHEAD = timedelta(hours=4)
BEHIND = timedelta(minutes=30)
REBUILD_MIN = 50_000

TEST_RE = re.compile(r'\b(npm (run )?test\b|npm run test:\w+|npx vitest|vitest run|npx playwright test)')
FAIL_RE = re.compile(r'\b[1-9]\d* (failed|failing)\b')
COMMIT_RE = re.compile(r'\bgit\b[^|;&\n]*\bcommit\b(?!-)')
GH_PR_RE = re.compile(r'\bgh pr (?:merge|create|view|checks|edit|comment|review|ready|diff)\s+(\d+)')
PR_URL_RE = re.compile(r'github\.com/' + re.escape(REPO_SLUG) + r'/pull/(\d+)')
CONV_TYPES = {'feat', 'fix', 'refactor', 'test', 'docs', 'chore', 'perf', 'ci', 'build', 'style', 'revert'}
MACHINE_PREFIXES = ('<', 'This session is being continued', '[SYSTEM', 'Caveat:')


# ---------------------------------------------------------------- pure helpers

_FRACTION = re.compile(r'\.(\d+)')


def parse_ts(s):
    """ISO time with Z, offsets and any number of fractional digits -> aware datetime."""
    if not s:
        return None
    s = str(s).strip().replace('Z', '+00:00')
    s = _FRACTION.sub(lambda m: '.' + (m.group(1) + '000000')[:6], s, count=1)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def local_day(d):
    return d.astimezone().strftime('%Y-%m-%d')


def local_time(d):
    return d.astimezone().strftime('%Y-%m-%dT%H:%M:%S')


def norm_model(m):
    if not m:
        return 'unknown'
    m = m.split('[')[0]
    # Gateways put the maker in front and spell versions with dots: ~anthropic/claude-opus-5.6 on OpenRouter,
    # global.anthropic.claude-opus-5-6 on Bedrock. A free model ends in :free or -free.
    m = re.sub(r'^(?:[a-z]+\.)?anthropic\.', '', m.split('/')[-1].lstrip('~')).replace(':free', '-free')
    if m.startswith('claude-'):
        m = m.replace('.', '-')
    return re.sub(r'-\d{8}$', '', m)


def zero():
    return dict.fromkeys(KINDS, 0)


def add(acc, u):
    for k in KINDS:
        acc[k] += u.get(k, 0)
    return acc


def context(u):
    return u['input'] + u['cw5'] + u['cw1h'] + u['cache_read']


def cost(model, u):
    p = PRICES.get(norm_model(model))
    if not p:
        return None
    pin, pout, pcr = p
    return (u['input'] * pin + u['cw5'] * pin * CACHE_WRITE_5M + u['cw1h'] * pin * CACHE_WRITE_1H
            + u['cache_read'] * pcr + u['output'] * pout) / 1e6


def est_price(model, day=None):
    """The estimated rate for a model on `day` (YYYY-MM-DD), or today's rate when no day is given."""
    if not model:
        return None
    if model in EST_PRICES:
        since, before = EST_CHANGES.get(model, (None, None))
        return before if day and since and day < since else EST_PRICES[model]
    if model.startswith('gemini') and 'flash' in model:
        return EST_PRICES['gemini-flash']
    return None


def est_cost(model, u, fallback=None, day=None):
    """Estimated cost of a GPT or Gemini call made on `day`, or a Claude call made outside Claude Code (at list price).
    A model the log doesn't name (Codex's 'unknown', its 'codex-auto-review' checker) takes the rate of `fallback`."""
    if model and model.startswith('claude'):
        return cost(model, u)
    p = est_price(model, day) or est_price(fallback, day)
    if not p:
        return None
    pin, pout, pcr = p
    return ((u['input'] + u['cw5'] + u['cw1h']) * pin + u['cache_read'] * pcr + u['output'] * pout) / 1e6


def price_rows():
    """Every rate for out/prices.json: Claude's list prices, then the estimates."""
    claude = [dict(model=m, input=p[0], output=p[1], cache_read=p[2], cache_write_5m=p[0] * CACHE_WRITE_5M,
                   cache_write_1h=p[0] * CACHE_WRITE_1H, as_of=PRICES_AS_OF) for m, p in PRICES.items()]
    return claude + est_price_rows()


def est_price_rows():
    """The estimates for out/prices.json. A rate that changed is listed twice: from the change, then before it."""
    def row(m, p, **when):
        return dict(model=m, input=p[0], output=p[1], cache_read=p[2], cache_write_5m=None, cache_write_1h=None,
                    as_of=EST_PRICES_AS_OF, estimated=True, **when)
    rows = []
    for m, p in EST_PRICES.items():
        if m in EST_CHANGES:
            since, before = EST_CHANGES[m]
            until = (date.fromisoformat(since) - timedelta(days=1)).isoformat()
            rows += [row(m, p, since=since), row(m, before, until=until)]
        else:
            rows.append(row(m, p))
    return rows


def usage_of(u):
    u = u or {}
    written = u.get('cache_creation_input_tokens') or 0
    split = u.get('cache_creation') or {}
    cw1h = split.get('ephemeral_1h_input_tokens') or 0
    cw5 = split.get('ephemeral_5m_input_tokens')
    if cw5 is None:
        cw5 = max(0, written - cw1h)
    return dict(
        input=u.get('input_tokens') or 0, cw5=cw5, cw1h=cw1h,
        cache_read=u.get('cache_read_input_tokens') or 0,
        output=u.get('output_tokens') or 0,
        thinking=(u.get('output_tokens_details') or {}).get('thinking_tokens') or 0)


def merge_usage(a, b):
    """One message is logged once per content block; keep the fullest count of each kind."""
    return {k: max(a.get(k, 0), b.get(k, 0)) for k in KINDS}


def is_human_prompt(d):
    if d.get('type') != 'user' or d.get('isSidechain') or d.get('isMeta'):
        return False
    origin = d.get('origin')
    if isinstance(origin, dict) and origin.get('kind'):
        return origin['kind'] == 'human'
    if d.get('promptSource') == 'system':
        return False
    c = (d.get('message') or {}).get('content')
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in c):
            return False
        c = ' '.join(b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text')
    text = (c or '').lstrip()
    return bool(text) and not text.startswith(MACHINE_PREFIXES)


CODEX_KEYS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
              'output_tokens', 'reasoning_output_tokens')


def codex_step(prev, total):
    """Codex logs running totals; return (new running total, this call's usage or None)."""
    cur = {k: total.get(k) or 0 for k in CODEX_KEYS}
    if prev is None or any(cur[k] < prev[k] for k in CODEX_KEYS):
        d = cur  # first call, or a fresh context after a reset
    else:
        d = {k: cur[k] - prev[k] for k in CODEX_KEYS}
    if not any(d.values()):
        return cur, None
    cached, written = d['cached_input_tokens'], d['cache_write_input_tokens']
    return cur, dict(input=max(0, d['input_tokens'] - cached - written), cw5=written, cw1h=0,
                     cache_read=cached, output=d['output_tokens'], thinking=d['reasoning_output_tokens'])


def codex_deltas(totals):
    out, prev = [], None
    for total in totals:
        prev, d = codex_step(prev, total)
        if d:
            out.append(d)
    return out


def codex_role(meta):
    src = meta.get('source')
    sub = src.get('subagent') if isinstance(src, dict) else None
    if meta.get('thread_source') == 'guardian_review' or (isinstance(sub, dict) and sub.get('other') == 'guardian'):
        return 'auto-review'
    if meta.get('originator') == 'codex_exec':
        return 'review'
    return 'agent'


def branch_index(prs):
    idx = defaultdict(list)
    for p in prs:
        idx[p['headRefName']].append(p)
    for v in idx.values():
        v.sort(key=lambda p: p['createdAt'])
    return idx


def pr_for_branch(idx, branch, at):
    """The PR on this branch that was still open (or closed within 12 hours) at `at`."""
    cands = idx.get(branch)
    if not cands:
        return None
    for p in cands:
        closed = parse_ts(p.get('closedAt') or p.get('mergedAt'))
        if closed is None or closed >= at - timedelta(hours=12):
            return p['number']
    return cands[-1]['number']


def anchor_task(anchors, session, at):
    lst = anchors.get(session)
    if not lst:
        return None
    prev = None
    for ts, key in lst:
        if ts >= at:
            if ts - at <= AHEAD:
                return key
            break
        prev = (ts, key)
    if prev and at - prev[0] <= BEHIND:
        return prev[1]
    return None


HEREDOC_RE = re.compile(r'(?<!<)<<-?\s*([\'"]?)([A-Za-z_]\w*)\1')
WRAPPERS = {'nohup', 'time', 'command', 'exec', 'env', 'caffeinate', 'nice', 'sudo',
            '!', '{', 'if', 'then', 'else', 'do', 'while', 'until'}


def drop_heredocs(cmd):
    out, ends = [], []
    for line in cmd.split('\n'):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        out.append(line)
        ends = [m.group(2) for m in HEREDOC_RE.finditer(line)]
    return '\n'.join(out)


def shell_commands(cmd):
    """The words of each simple command in a Bash command line, in order. Not a parser, just
    enough to tell what each command runs: heredoc bodies, comments and redirections are dropped,
    and a quoted string stays one word, so `pgrep -f "codex exec"` is a pgrep."""
    text = drop_heredocs(cmd).replace('\\\n', ' ')
    cmds, words, word = [], [], []
    state = {'started': False, 'target': False}

    def end_word():
        if word or state['started']:
            if state['target']:
                state['target'] = False
            else:
                words.append(''.join(word))
        del word[:]
        state['started'] = False

    def end_command():
        end_word()
        if words:
            cmds.append(list(words))
        del words[:]

    quote, i, n = None, 0, len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                word.append(ch)
        elif quote == '"':
            if ch == '\\' and i + 1 < n and text[i + 1] in '"\\$`':
                word.append(text[i + 1])
                i += 1
            elif ch == '"':
                quote = None
            else:
                word.append(ch)
        elif ch in '\'"':
            quote, state['started'] = ch, True
        elif ch == '\\' and i + 1 < n:
            word.append(text[i + 1])
            i += 1
        elif ch == '#' and not word and not state['started']:
            while i + 1 < n and text[i + 1] != '\n':
                i += 1
        elif ch in ' \t':
            end_word()
        elif ch in ';&|()`\n':
            end_command()
        elif ch in '<>':
            if word and ''.join(word).isdigit():  # the 2 in 2>&1
                del word[:]
            end_word()
            while i + 1 < n and text[i + 1] in '<>&':
                i += 1
            state['target'] = True
        else:
            word.append(ch)
        i += 1
    end_command()
    return cmds


def program(words):
    """A command's program and arguments, past variable assignments and wrappers like nohup or timeout 900."""
    i = 0
    while i < len(words):
        w = words[i]
        if re.match(r'^[A-Za-z_]\w*=', w):
            i += 1
        elif w in WRAPPERS or w in ('timeout', 'gtimeout'):
            i += 1
            while i < len(words) and words[i].startswith('-'):
                i += 1
            if w in ('timeout', 'gtimeout'):
                i += 1  # the duration
        else:
            break
    return words[i:]


def review_tools(cmd):
    """Every cross-model reviewer the command runs, in order: 'codex' (codex exec) and 'agy'
    (agy --print). Polls such as `pgrep -f "codex exec"` and mentions in text do not count."""
    found = []
    for words in shell_commands(cmd):
        argv = program(words)
        if not argv:
            continue
        name = os.path.basename(argv[0])
        if name == 'codex' and 'exec' in argv[1:]:
            found.append('codex')
        elif name == 'agy' and ('--print' in argv[1:] or '-p' in argv[1:]):
            found.append('agy')
    return list(dict.fromkeys(found))


def review_tool(cmd):
    """The first reviewer the command runs, else None."""
    found = review_tools(cmd)
    return found[0] if found else None


def resolve_dir(path, cwd):
    """An absolute folder for a cd or git -C argument, or None when it depends on a variable."""
    for home in ('${HOME}', '$HOME', '~'):
        if path == home or path.startswith(home + '/'):
            path = HOME + path[len(home):]
    if '$' in path or '`' in path or path.startswith('~') or path == '-':
        return None
    if not os.path.isabs(path):
        if cwd is None:
            return None
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def is_other_repo(path):
    """A folder under ~/code that is neither the Sable repo nor one of its worktrees, which live
    inside it or beside it as tattoo-app-<name>."""
    code, name = os.path.dirname(REPO), os.path.basename(REPO)
    if not path or not path.startswith(code + '/'):
        return False
    top = path[len(code) + 1:].split('/')[0]
    return top != name and not top.startswith(name + '-')


def commits_elsewhere(cmd):
    """Whether a git commit in this command ran in another repo under ~/code: after a cd there,
    or through git -C. Sessions start in the Sable repo, and its worktrees count as Sable."""
    cwd = REPO
    for words in shell_commands(cmd):
        argv = program(words)
        if not argv:
            continue
        if argv[0] in ('cd', 'pushd'):
            args = [w for w in argv[1:] if not w.startswith('-')]
            cwd = resolve_dir(args[0], cwd) if args else HOME
        elif os.path.basename(argv[0]) == 'git' and 'commit' in argv[1:]:
            where = cwd
            if '-C' in argv[:-1]:
                where = resolve_dir(argv[argv.index('-C') + 1], cwd)
            if is_other_repo(where):
                return True
    return False


def anchor_commits(commit_cmds, commits, pr_numbers):
    """Match each commit command to the commit it made. Returns [(session, time, task)] anchors
    and {sha: task}. A command that committed in another repo matches no commit, and its anchor
    has no task, so the work before it is not booked to a Sable commit made around the same time."""
    used, anchors, commit_task = set(), [], {}
    for cc in sorted(commit_cmds, key=lambda c: c['ts']):
        if cc.get('elsewhere'):
            anchors.append((cc['session'], cc['ts'], None))
            continue
        c = match_commit(commits, cc['ts'], used)
        if c:
            used.add(c['sha'])
            key = task_for_commit(c['subject'], c['short'], pr_numbers)
            commit_task[c['sha']] = key
            anchors.append((cc['session'], c['at'], key))
    return anchors, commit_task


def task_for_commit(subject, short, pr_numbers):
    m = re.search(r'\(#(\d+)\)\s*$', subject) or re.search(r'#(\d+)\b', subject)
    if m:
        n = int(m.group(1))
        return ('PR #%d' if n in pr_numbers else 'Issue #%d') % n
    return 'Commit ' + short


def match_commit(commits, at, used, window=timedelta(minutes=5)):
    best = None
    for c in commits:
        if c['sha'] in used:
            continue
        gap = abs(c['at'] - at)
        if gap <= window and (best is None or gap < best[0]):
            best = (gap, c)
    return best[1] if best else None


def conv_type(title):
    m = re.match(r'^\s*(\w+)(\([^)]*\))?!?:', title or '')
    if m and m.group(1).lower() in CONV_TYPES:
        return m.group(1).lower()
    return 'other'


def size_bucket(lines):
    if lines is None:
        return None
    if lines < 100:
        return 'S'
    if lines < 500:
        return 'M'
    if lines < 2000:
        return 'L'
    return 'XL'


def is_src(path):
    return (path.startswith('src/') and not path.startswith('src/test/')
            and '.test.' not in path and '.spec.' not in path)


def rework_count(task_files, shipped, main_commits, own=(), days=14):
    """Later `fix` commits on main, within `days`, that touch this task's source files."""
    src = {f for f in task_files if is_src(f)}
    if not src or shipped is None:
        return 0
    end = shipped + timedelta(days=days)
    n = 0
    for c in main_commits:
        if c['sha'] in own or not (shipped < c['at'] <= end):
            continue
        if conv_type(c['subject']) == 'fix' and src & set(c['files']):
            n += 1
    return n


ROLE_CODES = {'main': 0, 'agent': 0, 'subagent': 1, 'review': 2, 'auto-review': 3}


def build_waveform(replies, codex_rows, since, agy_rows=(), main_commits=(), opencode_rows=()):
    """Every Claude reply and Codex, Antigravity and opencode call since `since`, oldest first, as compact rows:
    [unix time, model index, tool (0 Claude, 1 Codex, 2 Antigravity, 3 opencode), context, output, cache written,
    rebuild 0/1, role (0 main/agent, 1 subagent, 2 review, 3 auto-review), task index or -1, project index,
    session index or -1].
    `projects` lists project names in first-seen order (a record with no project counts as 'Unknown').
    `sessions` lists session id strings in first-seen order; sessions are keyed by (tool, id) so the same id
    from two tools gets two entries, and a record with no session gets -1 and adds nothing.
    `merges` lists every commit on main since `since`, oldest first, as [unix time, short sha, subject, PR number
    or None], the PR being the last trailing '(#N)' in the subject. Readers that only use elements 0-8 keep working.
    Antigravity and opencode can run Claude models too, so the tool, not the model, says where a call came from."""
    calls = []
    for r in replies:
        if r['ts'] >= since:
            role = 'subagent' if r['sidechain'] else 'main'
            calls.append((r['ts'], 0, r['model'], r['usage'], 1 if r.get('rebuild') else 0, role, r.get('task'), r.get('project'), r.get('session')))
    for c in codex_rows:
        if c['ts'] >= since:
            calls.append((c['ts'], 1, c['model'], c['usage'], 0, c['role'], c.get('task'), c.get('project'), c.get('session')))
    for tool, a in [(2, a) for a in agy_rows] + [(3, o) for o in opencode_rows]:
        if a['ts'] >= since:
            calls.append((a['ts'], tool, a['model'], a['usage'], 0, a['role'], a.get('task'), a.get('project'), a.get('session')))
    calls.sort(key=lambda c: c[0])
    models, tasks, projects, sessions, rows = {}, {}, {}, {}, []
    for ts, tool, model, u, rebuild, role, task, project, session in calls:
        m = models.setdefault(model, len(models))
        k = tasks.setdefault(task, len(tasks)) if task else -1
        p = projects.setdefault(project or 'Unknown', len(projects))
        sx = sessions.setdefault((tool, session), len(sessions)) if session else -1
        rows.append([int(ts.timestamp()), m, tool, context(u), u['output'], u['cw5'] + u['cw1h'],
                     rebuild, ROLE_CODES.get(role, 0), k, p, sx])
    merges = []
    for c in sorted((c for c in main_commits if c['at'] >= since), key=lambda c: c['at']):
        found = re.findall(r'\(#(\d+)\)', c['subject'] or '')
        pr = int(found[-1]) if found and re.search(r'\(#\d+\)\s*$', c['subject']) else None
        merges.append([int(c['at'].timestamp()), c['short'], c['subject'], pr])
    return dict(fields=['t', 'model', 'tool', 'context', 'output', 'cache_write', 'rebuild', 'role', 'task', 'project',
                        'session'],
                models=list(models), tasks=list(tasks), projects=list(projects),
                sessions=[sid for _, sid in sessions], merges=merges, rows=rows)


# ---------------------------------------------------------------- loaders


def zstd_binary():
    # Python 3.8 has no zstd module, so compressed logs go through the zstd tool.
    # launchd starts jobs with a bare PATH, hence the fixed fallbacks.
    for p in (shutil.which('zstd'), '/usr/local/bin/zstd', '/opt/homebrew/bin/zstd'):
        if p and os.path.exists(p):
            return p
    raise RuntimeError('Codex keeps older sessions as .jsonl.zst, and reading them needs the zstd tool.')


def iter_jsonl(path):
    if path.endswith('.zst'):
        proc = subprocess.Popen([zstd_binary(), '-dcq', path], stdout=subprocess.PIPE)
        f = io.TextIOWrapper(proc.stdout, encoding='utf-8', errors='replace')
    else:
        proc, f = None, open(path, encoding='utf-8', errors='replace')
    try:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
    finally:
        f.close()
        if proc:
            proc.wait()


def codex_files(dirs):
    """Every Codex session log under `dirs`, plain or zstd-compressed, each session once.
    Codex compresses older sessions in place and moves some to archived_sessions/."""
    found = {}
    for d in dirs:
        for pattern in ('*.jsonl', '*.jsonl.zst'):
            for path in glob.glob(os.path.join(d, '**', pattern), recursive=True):
                key = os.path.basename(path)[:-4] if path.endswith('.zst') else os.path.basename(path)
                if key not in found or found[key].endswith('.zst') and not path.endswith('.zst'):
                    found[key] = path
    return sorted(found.values())


def shrunk_days(old_daily, new_daily):
    """(day, tool, old tokens, new tokens) wherever a rebuild holds fewer tokens than the
    last snapshot did. Totals for a past day only ever grow, so a drop means logs went missing."""
    def totals(rows):
        t = Counter()
        for r in rows:
            t[(r['day'], r['tool'])] += sum(r.get(k) or 0 for k in KINDS)
        return t
    old, new = totals(old_daily), totals(new_daily)
    return [(day, tool, n, new.get((day, tool), 0)) for (day, tool), n in sorted(old.items())
            if new.get((day, tool), 0) < n]


# ---------------------------------------------------------------- Gemini: Antigravity and the Gemini CLI


def pb_fields(buf):
    """(field, wire type, value) for each field of a protobuf message, without a schema."""
    i, n = 0, len(buf)

    def varint():
        nonlocal i
        v = s = 0
        while True:
            b = buf[i]
            i += 1
            v |= (b & 0x7f) << s
            s += 7
            if b < 0x80:
                return v

    while i < n:
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            value = varint()
        elif wire == 2:
            size = varint()
            if i + size > n:
                raise ValueError('field runs past the end')
            value, i = buf[i:i + size], i + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value, i = buf[i:i + size], i + size
        else:
            raise ValueError('wire type %d' % wire)
        yield field, wire, value


def pb_get(buf, *path):
    """The first value at a path of field numbers, or None when it is missing or the bytes are not a message."""
    try:
        for field in path:
            if not isinstance(buf, (bytes, bytearray)):
                return None
            buf = next((v for f, _, v in pb_fields(buf) if f == field), None)
            if buf is None:
                return None
        return buf
    except (IndexError, ValueError):
        return None


def pb_all(buf, field):
    out = []
    try:
        for f, _, v in pb_fields(buf or b''):
            if f == field:
                out.append(v)
    except (IndexError, ValueError):
        pass
    return out


def text_of(v):
    return v.decode('utf-8', 'replace') if isinstance(v, (bytes, bytearray)) else None


def file_path(uri):
    p = text_of(uri) if not isinstance(uri, str) else uri
    if not p:
        return None
    return unquote(p[len('file://'):]) if p.startswith('file://') else p


def antigravity_generation(blob):
    """One model call from an Antigravity gen_metadata row. Field numbers were read off real
    conversations (Oct 2026): 1 is the call, 1.17.2 its usage, 1.21 the model's display name."""
    call = pb_get(blob, 1)
    usage = pb_get(call, 17, 2)
    if not isinstance(usage, (bytes, bytearray)):
        return None
    n = {}
    try:
        n = {f: v for f, w, v in pb_fields(usage) if w == 0}
    except (IndexError, ValueError):
        pass
    request = ''
    for msg in pb_all(call, 2):
        body = text_of(pb_get(msg, 3)) or ''
        if body.startswith('<USER_REQUEST>'):
            request = body[len('<USER_REQUEST>'):].split('</USER_REQUEST>')[0].strip()
            break
    return dict(exec=text_of(pb_get(blob, 4)), code=n.get(1), name=text_of(pb_get(call, 21)),
                slug=text_of(pb_get(call, 19)), request=request,
                usage=dict(input=n.get(2, 0), cw5=n.get(4, 0), cw1h=0, cache_read=n.get(5, 0),
                           output=n.get(3, 0), thinking=n.get(9, 0)))


def antigravity_model(name):
    """'Gemini 3.6 Flash (Medium)' -> 'gemini-3.6-flash'. The effort level in brackets is dropped,
    and Claude models take Claude Code's ids so the same model adds up across tools. The planner in
    Antigravity's two-model mode is logged as 'Orchestrator (Argon)': that is Gemini 4 Argon."""
    m = re.match(r'^Orchestrator \((\w+)\)$', name.strip())
    if m:
        return 'gemini-4-' + m.group(1).lower()
    base = name.strip()
    if base.endswith(')') and '(' in base:
        prefix, tail = base.rsplit('(', 1)
        if ')' not in tail[:-1]:
            base = prefix.rstrip()
    slug = '-'.join(base.lower().split())
    return slug.replace('.', '-') if slug.startswith('claude-') else slug


def antigravity_mode(name):
    """'plan' or 'execute' for the two halves of Antigravity's two-model mode, else 'single'."""
    name = name or ''
    return 'plan' if name.startswith('Orchestrator') else 'execute' if '(Orchestrator)' in name else 'single'


def antigravity_effort(name):
    """The effort setting in brackets ('Low', 'Medium', 'High'), else None."""
    m = re.search(r'\((Low|Medium|High)\)\s*$', name or '')
    return m.group(1) if m else None


def name_models(gens):
    """A model id per generation. Older calls carry only a model code, so they borrow the
    name another call with the same code carries, else the internal slug."""
    known = {}
    for g in gens:
        if g['name'] and g['code'] is not None:
            known.setdefault(g['code'], antigravity_model(g['name']))
    return [antigravity_model(g['name']) if g['name'] else known.get(g['code']) or g['slug'] or 'unknown'
            for g in gens]


def is_sable_folder(path):
    p = file_path(path)
    if not p:
        return False
    p = p.rstrip('/')
    # Also a Claude Code scratchpad from one of this repo's sessions.
    return p == REPO or p.startswith(REPO + '/') or (REPO.replace('/', '-') + '/') in p


SABLE = 'Sable'
# Folders under these, in the home folder, each hold one project per subfolder.
PROJECT_PARENTS = ('code', 'Documents', 'Desktop', 'Projects', 'src')


def encoded(path):
    """A folder as Claude Code writes it into a path: every character but letters and digits as '-'."""
    return re.sub(r'[^A-Za-z0-9]', '-', path)


@lru_cache(maxsize=None)
def code_folders():
    try:
        return sorted(os.listdir(os.path.join(HOME, 'code')))
    except OSError:
        return []


def project_of(path):
    """The project a folder belongs to. Sable for its checkout, worktrees, sibling clones
    (tattoo-app-*) and Claude scratchpads; else the folder under ~/code (or ~/Documents and
    the like). 'Unknown' when no folder is on record, 'Other' for one outside the home folder."""
    p = file_path(path)
    if not p:
        return 'Unknown'
    p = p.rstrip('/') or '/'
    if is_sable_folder(p) or any(part.startswith(os.path.basename(REPO)) for part in p.split('/')):
        return SABLE
    # A Claude Code project folder or scratchpad, named after the folder its session ran in.
    m = re.search(re.escape(encoded(os.path.join(HOME, 'code')) + '-') + r'([^/]+)', p)
    if m:
        name = m.group(1)
        hits = [f for f in code_folders() if name == encoded(f) or name.startswith(encoded(f) + '-')]
        return max(hits, key=len) if hits else name
    if p == HOME:
        return 'Home'
    if not p.startswith(HOME + '/'):
        return 'Other'
    parts = p[len(HOME) + 1:].split('/')
    if parts[0] == '.codex' and len(parts) > 3 and parts[1] == 'worktrees':
        return parts[3]
    return parts[1] if parts[0] in PROJECT_PARENTS and len(parts) > 1 else parts[0]


SABLE_WORDS = re.compile(r'\bsable\b|\btattoo', re.I)


def antigravity_is_sable(folder, request):
    """A folder on record decides. Without one, the request must name Sable and no other project folder."""
    if folder:
        return is_sable_folder(folder)
    text = request or ''
    parent = os.path.dirname(REPO) + '/'
    others = [m for m in re.findall(re.escape(parent) + r'([^/\s\'"`]+)', text) if m != os.path.basename(REPO)]
    return bool(SABLE_WORDS.search(text)) and not others


AGY_WORKSPACE = re.compile(r'workspaceDirs=\[([^\]]*)\]')
AGY_CREATED = re.compile(r'Created conversation ([0-9a-f-]{36})')


def antigravity_cli_folders(logs, history):
    """{conversation id: folder} from the agy CLI's logs and prompt history, and the ids typed into
    interactively. Each log is one CLI run: it names its workspace, then each conversation it creates."""
    folders, interactive = {}, set()
    for lines in logs:
        current = None
        for line in lines:
            m = AGY_WORKSPACE.search(line)
            if m:
                current = (m.group(1).split() or [None])[0]
            m = AGY_CREATED.search(line)
            if m and current:
                folders.setdefault(m.group(1), current)
    for line in history:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        cid = d.get('conversationId') if isinstance(d, dict) else None
        if cid:
            interactive.add(cid)
            if d.get('workspace'):
                folders.setdefault(cid, d['workspace'])
    return folders, interactive


def gemini_cli_usage(tok):
    """Gemini counts cached tokens inside input, and thinking outside output."""
    cached, thoughts = tok.get('cached') or 0, tok.get('thoughts') or 0
    return dict(input=max(0, (tok.get('input') or 0) - cached) + (tok.get('tool') or 0), cw5=0, cw1h=0,
                cache_read=cached, output=(tok.get('output') or 0) + thoughts, thinking=thoughts)


def gemini_cli_replies(records):
    """Model replies in a Gemini CLI chat log, each once: the log rewrites a message as it streams."""
    msgs = {}
    for r in records:
        s = r.get('$set')
        batch = list(s['messages']) if isinstance(s, dict) and isinstance(s.get('messages'), list) else []
        if r.get('id'):
            batch.append(r)
        for m in batch:
            if isinstance(m, dict) and m.get('id'):
                msgs[m['id']] = m
    out = []
    for m in msgs.values():
        ts = parse_ts(m.get('timestamp'))
        if m.get('type') == 'gemini' and isinstance(m.get('tokens'), dict) and ts:
            out.append(dict(ts=ts, model=norm_model(m.get('model')), usage=gemini_cli_usage(m['tokens'])))
    return sorted(out, key=lambda r: r['ts'])


def sh(args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError('%s failed: %s' % (' '.join(args[:3]), r.stderr.strip()[:300]))
    return r.stdout


def result_text(block, tur):
    if isinstance(tur, dict) and ('stdout' in tur or 'stderr' in tur):
        return '%s\n%s' % (tur.get('stdout') or '', tur.get('stderr') or '')
    c = block.get('content')
    if isinstance(c, list):
        return '\n'.join(x.get('text', '') for x in c if isinstance(x, dict))
    return c or ''


def load_claude():
    files = glob.glob(os.path.join(CLAUDE_DIR, '**', '*.jsonl'), recursive=True)
    replies, tool_uses, results = {}, {}, {}
    prompts, compactions, pr_links, titles, seen = [], [], [], {}, set()
    projects = {}
    for path in files:
        for d in iter_jsonl(path):
            kind = d.get('type')
            uid = d.get('uuid')
            if kind == 'assistant':
                msg = d.get('message') or {}
                mid, model, ts = msg.get('id'), msg.get('model'), parse_ts(d.get('timestamp'))
                if not mid or not ts or model in (None, '<synthetic>'):
                    continue
                u = usage_of(msg.get('usage'))
                r = replies.get(mid)
                if r is None:
                    where = d.get('cwd') or path
                    if where not in projects:
                        projects[where] = project_of(where)
                    r = replies[mid] = dict(
                        id=mid, session=d.get('sessionId'), ts=ts, model=norm_model(model),
                        branch=d.get('gitBranch'), sidechain=bool(d.get('isSidechain')), usage=u, tools=0,
                        project=projects[where])
                else:
                    r['usage'] = merge_usage(r['usage'], u)
                for b in msg.get('content') or []:
                    if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('id') not in tool_uses:
                        inp = b.get('input') if isinstance(b.get('input'), dict) else {}
                        tool_uses[b['id']] = dict(reply=mid, name=b.get('name'), command=inp.get('command'))
                        r['tools'] += 1
            elif kind == 'user':
                if uid in seen:
                    continue
                seen.add(uid)
                if is_human_prompt(d):
                    prompts.append(dict(session=d.get('sessionId'), ts=parse_ts(d.get('timestamp'))))
                c = (d.get('message') or {}).get('content')
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get('type') == 'tool_result':
                            results[b.get('tool_use_id')] = dict(
                                ts=parse_ts(d.get('timestamp')), error=bool(b.get('is_error')),
                                text=result_text(b, d.get('toolUseResult'))[-20000:])
            elif kind == 'system' and d.get('subtype') == 'compact_boundary':
                if uid in seen:
                    continue
                seen.add(uid)
                compactions.append(dict(session=d.get('sessionId'), ts=parse_ts(d.get('timestamp'))))
            elif kind == 'pr-link' and d.get('prRepository') == REPO_SLUG:
                pr_links.append(dict(session=d.get('sessionId'), ts=parse_ts(d.get('timestamp')),
                                     pr=int(d.get('prNumber'))))
            elif kind == 'ai-title' and d.get('aiTitle'):
                titles[d.get('sessionId')] = d['aiTitle']
    return dict(replies=sorted(replies.values(), key=lambda r: r['ts']), tool_uses=tool_uses,
                results=results, prompts=[p for p in prompts if p['ts']], compactions=compactions,
                pr_links=pr_links, titles=titles, files=len(files))


def load_codex():
    rows, sessions = [], 0
    for path in codex_files(CODEX_DIRS):
        meta, model, prev, calls = None, None, None, []
        for d in iter_jsonl(path):
            kind, p = d.get('type'), d.get('payload') or {}
            if kind == 'session_meta' and meta is None:
                meta = p
            elif kind == 'turn_context':
                model = p.get('model') or model
            elif kind == 'event_msg' and p.get('type') == 'token_count':
                total = (p.get('info') or {}).get('total_token_usage')
                if total:
                    prev, u = codex_step(prev, total)
                    if u:
                        calls.append((parse_ts(d.get('timestamp')), model, u))
        if not meta:
            continue
        git = meta.get('git') or {}
        project = SABLE if REPO_SLUG in (git.get('repository_url') or '') else project_of(meta.get('cwd'))
        sessions += 1
        sid, role, branch = meta.get('id') or meta.get('session_id'), codex_role(meta), git.get('branch')
        for ts, m, u in calls:
            if ts:
                rows.append(dict(session=sid, ts=ts, model=norm_model(m), role=role, branch=branch, usage=u,
                                 project=project))
    return rows, sessions


@contextmanager
def db_copy(path):
    """A connection to a copy of a SQLite file (with its write-ahead log), so the tool that owns it is never
    locked out and nothing in its folder changes."""
    tmp = tempfile.mkdtemp(prefix='ledger-')
    try:
        copy = os.path.join(tmp, 'c.db')
        for suffix in ('', '-wal'):
            if os.path.exists(path + suffix):
                shutil.copyfile(path + suffix, copy + suffix)
        con = sqlite3.connect(copy)
        try:
            yield con
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def read_antigravity_db(path):
    """One Antigravity conversation, read from a copy of its database."""
    with db_copy(path) as con:
        traj = (con.execute('select data from trajectory_metadata_blob').fetchone() or [None])[0]
        started = {}
        for (meta,) in con.execute('select metadata from steps'):
            ex, at = text_of(pb_get(meta, 12)), pb_get(meta, 1, 1)
            if ex and isinstance(at, int):
                started[ex] = min(at, started.get(ex, at))
        gens = [g for g in (antigravity_generation(b) for (b,) in con.execute('select data from gen_metadata order by idx')) if g]
    created = pb_get(traj, 2, 1)
    for g in gens:
        at = started.get(g['exec']) or (created if isinstance(created, int) else None)
        g['ts'] = datetime.fromtimestamp(at, timezone.utc) if at else None
    return dict(id=os.path.basename(path)[:-len('.db')], folder=file_path(pb_get(traj, 1, 1) or pb_get(traj, 7)),
                request=next((g['request'] for g in gens if g['request']), ''), gens=gens)


# Commands that put an Antigravity conversation on a branch. A bare checkout of a file is skipped.
AGY_BRANCH_RES = [
    re.compile(r'\bgit (?:checkout|switch)\s+-[bcBC]\s+([\w./-]+)'),
    re.compile(r'\bgit (?:checkout|switch)\s+(?!-)([\w./-]+)(?=\s*(?:$|[;&|)]))'),
    re.compile(r'\bgit worktree add\b[^;&|]*?\s-[bB]\s+([\w./-]+)'),
    re.compile(r'\bgh pr create\b[^;&|]*?--head\s+([\w./-]+)'),
    re.compile(r'\bgit push\b[^;&|]*?\borigin\s+([\w./-]+)'),
]
AGY_LAUNCH_WINDOW = timedelta(minutes=10)


def antigravity_signals(records):
    """(time, branch, PR number) each time an Antigravity conversation moved onto a branch or acted
    on a PR, read from the commands in its transcript, in order. Requests are not read: naming a PR
    is not working on it."""
    out = []
    for e in records:
        at = parse_ts(e.get('created_at'))
        if not at:
            continue
        for tc in e.get('tool_calls') or []:
            if tc.get('name') != 'run_command':
                continue
            cmd = (tc.get('args') or {}).get('CommandLine') or ''
            if cmd.startswith('"'):
                try:
                    cmd = json.loads(cmd)
                except ValueError:
                    pass
            if not isinstance(cmd, str):
                continue
            for n in GH_PR_RE.findall(cmd) + PR_URL_RE.findall(cmd):
                out.append((at, None, int(n)))
            for rx in AGY_BRANCH_RES:
                for b in rx.findall(cmd):
                    if b != 'HEAD' and not re.search(r'\.\w{1,4}$', b):
                        out.append((at, b, None))
    return out


def antigravity_task(signals, at, idx, pr_nums):
    """The task an Antigravity call at `at` worked on: the PR of the latest signal before it, or of
    the conversation's first signal when it came before any. Main, or a branch with no PR, is none."""
    if not signals:
        return None
    before = [s for s in signals if s[0] <= at]
    _, branch, n = before[-1] if before else signals[0]
    if n:
        return 'PR #%d' % n if n in pr_nums else None
    if branch in MAIN_BRANCHES:
        return None
    n = pr_for_branch(idx, branch, at)
    return 'PR #%d' % n if n else None


def launched_by(launches, start):
    """The task of the `agy --print` run Claude Code launched that began a conversation at `start`:
    the latest launch up to a minute after it and no more than AGY_LAUNCH_WINDOW before it."""
    best = None
    for ts, task in launches:
        if ts - timedelta(minutes=1) <= start <= ts + AGY_LAUNCH_WINDOW:
            best = task
    return best


def load_antigravity(saved_folders):
    """Model calls from every Antigravity conversation, each booked to a project, plus every
    folder the agy logs named (to keep), and counts of how each conversation was placed."""
    cli = ANTIGRAVITY_DIRS[0]
    logs = []
    for p in sorted(glob.glob(os.path.join(cli, 'log', '*.log'))):
        with open(p, encoding='utf-8', errors='replace') as f:
            logs.append(f.readlines())
    history = []
    if os.path.exists(os.path.join(cli, 'history.jsonl')):
        with open(os.path.join(cli, 'history.jsonl'), encoding='utf-8', errors='replace') as f:
            history = f.readlines()
    found, interactive = antigravity_cli_folders(logs, history)
    folders = dict(saved_folders)
    folders.update(found)

    convs, stats = [], Counter()
    for d in ANTIGRAVITY_DIRS:
        for path in sorted(glob.glob(os.path.join(d, 'conversations', '*.db'))):
            try:
                c = read_antigravity_db(path)
            except sqlite3.DatabaseError:
                stats['unreadable'] += 1
                continue
            c['ide'] = d != cli
            log = os.path.join(d, 'brain', c['id'], '.system_generated', 'logs', 'transcript.jsonl')
            c['signals'] = antigravity_signals(iter_jsonl(log)) if os.path.exists(log) else []
            convs.append(c)
    # Names are learnt across every conversation, Sable or not, so older calls can borrow them.
    every = [g for c in convs for g in c['gens']]
    full = {}
    for g in every:
        if g['name'] and g['code'] is not None:
            full.setdefault(g['code'], g['name'])
    for g, model in zip(every, name_models(every)):
        g['model'] = model
        name = g['name'] or full.get(g['code'])
        g['mode'], g['effort'] = antigravity_mode(name), antigravity_effort(name)
    rows = []
    for c in convs:
        folder = c['folder'] or folders.get(c['id'])
        # With no folder on record, a request that names Sable still places it.
        project = project_of(folder) if folder else SABLE if antigravity_is_sable(None, c['request']) else 'Unknown'
        if project == SABLE:
            stats['by folder' if c['folder'] else 'by log' if folder else 'by request'] += 1
        else:
            stats['other'] += 1
        role = 'agent' if c['ide'] or c['id'] in interactive else 'review'
        signals = c['signals'] if project == SABLE else []
        rows += [dict(ts=g['ts'], tool='Antigravity', model=g['model'], role=role, usage=g['usage'], project=project,
                      session=c['id'], signals=signals, mode=g['mode'], effort=g['effort'])
                 for g in c['gens'] if g['ts']]
    return rows, folders, stats


def load_gemini_cli():
    """Replies from the Gemini CLI (before agy), each booked to its chat's project root."""
    rows = []
    for project in sorted(glob.glob(os.path.join(GEMINI_CLI_DIR, '*'))):
        try:
            with open(os.path.join(project, '.project_root')) as f:
                root = f.read().strip()
        except OSError:
            root = None
        for path in sorted(glob.glob(os.path.join(project, 'chats', '*.jsonl'))):
            rows += [dict(r, tool='Gemini CLI', role='agent', project=project_of(root))
                     for r in gemini_cli_replies(iter_jsonl(path))]
    return rows


def opencode_call(mid, session, parent, folder, data):
    """One opencode model call, or None for a message that used no tokens (a failed call, say). opencode counts
    cached tokens outside input and thinking outside output. `cost` is what opencode worked out for the call; it is
    None when it recorded nothing for a model that isn't free, so a missing price can't pass for a free call."""
    tok, model, at = data.get('tokens') or {}, data.get('model') or {}, (data.get('time') or {}).get('created')
    cache, thinking = tok.get('cache') or {}, tok.get('reasoning') or 0
    u = dict(input=tok.get('input') or 0, cw5=cache.get('write') or 0, cw1h=0, cache_read=cache.get('read') or 0,
             output=(tok.get('output') or 0) + thinking, thinking=thinking)
    if not at or not any(u.values()):
        return None
    name, spent = norm_model(model.get('id')), data.get('cost') or 0
    return dict(id=mid, session=session, at=int(at), model=name, provider=model.get('providerID') or 'unknown',
                role='subagent' if parent else 'agent', project=project_of(folder), usage=u,
                cost=spent if spent > 0 else 0 if name.endswith('-free') else None)


def read_opencode_db(path):
    """Every model call in an opencode database, read from a copy so a running opencode is never locked."""
    with db_copy(path) as con:
        rows = con.execute("select m.id, m.session_id, s.parent_id, s.directory, m.data from session_message m "
                           "join session_v2 s on s.id = m.session_id where m.type = 'assistant'").fetchall()
    calls = (opencode_call(mid, sid, parent, folder, json.loads(data)) for mid, sid, parent, folder, data in rows)
    return [c for c in calls if c]


def load_opencode(saved, folder=None):
    """Every opencode call on this Mac plus any saved earlier that are gone from it: (rows, calls to save)."""
    calls = {c['id']: c for c in saved}
    for path in sorted(glob.glob(os.path.join(folder or OPENCODE_DIR, 'opencode*.db'))):
        try:
            calls.update((c['id'], c) for c in read_opencode_db(path))
        except (sqlite3.DatabaseError, ValueError) as e:  # an update can move its tables; the rest must still publish
            print('opencode: could not read %s (%s), so only calls saved earlier are counted.' % (
                os.path.basename(path), e))
    keep = sorted(calls.values(), key=lambda c: (c['at'], c['id']))
    return [dict(c, ts=datetime.fromtimestamp(c['at'] / 1000, timezone.utc), tool='opencode', task=None)
            for c in keep], keep


def cloud_rows(doc):
    """One usage row per day of each imported cloud session."""
    return [dict(day=d['day'], model=s['model'], project=s['project'], replies=d['replies'],
                 usage=dict(input=d['input'], cw5=d['cw5'], cw1h=d['cw1h'], cache_read=d['cache_read'],
                            output=d['output'], thinking=0))
            for s in doc.get('sessions', []) for d in s['days']]


def load_cloud():
    if not os.path.exists(CLOUD_FILE):
        return []
    with open(CLOUD_FILE) as f:
        return cloud_rows(json.load(f))


def load_git():
    commits = []
    for line in sh(['git', 'log', '--all', '--since=' + SINCE, '--format=%H%x1f%h%x1f%cI%x1f%s'], REPO).splitlines():
        sha, short, at, subject = line.split('\x1f', 3)
        commits.append(dict(sha=sha, short=short, at=parse_ts(at), subject=subject))
    main = []
    out = sh(['git', 'log', 'origin/main', '--first-parent', '--since=' + SINCE, '--numstat',
              '--format=%x1e%H%x1f%h%x1f%cI%x1f%s'], REPO)
    for block in out.split('\x1e')[1:]:
        lines = block.strip('\n').split('\n')
        sha, short, at, subject = lines[0].split('\x1f', 3)
        files, changed = [], 0
        for ln in lines[1:]:
            parts = ln.split('\t')
            if len(parts) == 3:
                files.append(parts[2])
                changed += sum(int(x) for x in parts[:2] if x.isdigit())
        main.append(dict(sha=sha, short=short, at=parse_ts(at), subject=subject, files=files, lines=changed))
    return commits, main


def load_github():
    prs = json.loads(sh(['gh', 'pr', 'list', '--repo', REPO_SLUG, '--state', 'all', '--limit', '500', '--json',
                         'number,title,headRefName,createdAt,mergedAt,closedAt,state,additions,deletions,'
                         'changedFiles,closingIssuesReferences,url']))
    counts, cursor = {}, None
    owner, name = REPO_SLUG.split('/')
    while True:
        q = ('query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){'
             'pullRequests(first:100,after:$after){pageInfo{hasNextPage endCursor}'
             'nodes{number commits{totalCount}}}}}')
        args = ['gh', 'api', 'graphql', '-f', 'query=' + q, '-f', 'owner=' + owner, '-f', 'name=' + name]
        if cursor:
            args += ['-f', 'after=' + cursor]
        page = json.loads(sh(args))['data']['repository']['pullRequests']
        counts.update({n['number']: n['commits']['totalCount'] for n in page['nodes']})
        if not page['pageInfo']['hasNextPage']:
            break
        cursor = page['pageInfo']['endCursor']
    for p in prs:
        p['commit_count'] = counts.get(p['number'])
    issues = json.loads(sh(['gh', 'issue', 'list', '--repo', REPO_SLUG, '--state', 'all', '--limit', '500',
                            '--json', 'number,title,url,state']))
    runs = json.loads(sh(['gh', 'run', 'list', '--repo', REPO_SLUG, '--limit', '1000', '--json',
                          'headBranch,headSha,conclusion,event,workflowName,createdAt']))
    return prs, issues, runs


# ---------------------------------------------------------------- build


def ci_summary(runs):
    """CI cycles = distinct commits CI ran on; a cycle fails if any CI run on it failed."""
    by_sha = {}
    for r in sorted(runs, key=lambda r: r['createdAt']):
        s = by_sha.setdefault(r['headSha'], dict(at=r['createdAt'], ok=True, done=False))
        if r.get('conclusion') in ('failure', 'timed_out', 'startup_failure'):
            s['ok'] = False
        if r.get('conclusion'):
            s['done'] = True
    cycles = sorted((s for s in by_sha.values() if s['done']), key=lambda s: s['at'])
    if not cycles:
        return 0, 0, None
    return len(cycles), sum(1 for s in cycles if not s['ok']), cycles[0]['ok']


def _usd(x):
    return '$%.2f' % x if x < 10 else '${:,.0f}'.format(x)


def _tok(n):
    return '%.1fM' % (n / 1e6) if n >= 1e6 else '%.0fk' % (n / 1e3)


def _pct(x):
    return '%d%%' % round(100 * x)


def _day(day):
    d = date.fromisoformat(day)
    return '%s %d %s' % (d.strftime('%a'), d.day, d.strftime('%b'))


def insights(daily, tasks):
    """Tips on working better, and trends worth knowing, from the daily and task rows.

    Weeks count back from the last day Claude Code was used, the same weeks the page's
    figures use. Each rule speaks only when the data backs it; tips come before trends."""
    claude = [r for r in daily if r['tool'] == 'Claude Code']
    if not claude:
        return dict(through=None, items=[])
    end = max(r['day'] for r in claude)
    end_d = date.fromisoformat(end)
    age = lambda day: (end_d - date.fromisoformat(day)).days
    window = lambda rows, lo, hi: [r for r in rows if lo <= age(r['day']) < hi]
    spend = lambda rows: sum(r['cost_usd'] or 0 for r in rows)
    replies = lambda rows: sum(r['replies'] for r in rows)
    w0, w1, w2, w3 = (window(claude, lo, lo + 7) for lo in (0, 7, 14, 21))
    # What every AI spent on a task: Claude at list prices, GPT and Gemini estimated. Claude's cost alone
    # would read as a saving whenever the work moved to another AI.
    all_in = lambda t: sum(t.get(k) or 0 for k in ('cost_usd', 'codex_cost_usd', 'gemini_cost_usd'))
    tips, trends = [], []

    # Spend: this week against last, and whether it keeps climbing.
    c0, c1, c2, c3 = spend(w0), spend(w1), spend(w2), spend(w3)
    if c1:
        change = c0 / c1 - 1
        title = ('Claude spend about level with the week before' if abs(change) < 0.1 else
                 'Claude spend %s %s on the week before' % ('up' if change > 0 else 'down', _pct(abs(change))))
        detail = '%s in the last 7 days, against %s.' % (_usd(c0), _usd(c1))
        if c0 > c1 > c2 > 0:
            detail += ' That is the third week running it has risen.'
        elif c2 and c3:
            detail += ' The two weeks before: %s and %s.' % (_usd(c2), _usd(c3))
        by_day = Counter()
        for r in w0:
            by_day[r['day']] += r['cost_usd'] or 0
        if by_day:
            top_day, top = by_day.most_common(1)[0]
            detail += ' Busiest day: %s, at %s.' % (_day(top_day), _usd(top))
        trends.append(dict(kind='trend', area='spend', title=title, detail=detail))

    # Models: Opus doing nearly everything, while Sonnet does small jobs for far less.
    last28 = window(claude, 0, 28)
    opus_share = spend([r for r in last28 if 'opus' in r['model']]) / spend(last28) if spend(last28) else 0
    small = [t for t in tasks if t.get('size') in ('S', 'M') and t.get('shipped') and t.get('cost_usd')
             and t.get('primary_model')]
    opus = [t for t in small if 'opus' in t['primary_model']]
    sonnet = [t for t in small if 'sonnet' in t['primary_model']]
    if opus_share >= 0.8 and len(opus) >= 3 and len(sonnet) >= 3:
        mo, ms = median(t['cost_usd'] for t in opus), median(t['cost_usd'] for t in sonnet)
        if ms < 0.6 * mo:
            detail = ('Opus took %s of Claude spend in the last 28 days, yet small and medium tasks cost a median '
                      '%s on Opus and %s on Sonnet' % (_pct(opus_share), _usd(mo), _usd(ms)))
            fo = [t['ci_first_pass'] for t in opus if t.get('ci_first_pass') is not None]
            fs = [t['ci_first_pass'] for t in sonnet if t.get('ci_first_pass') is not None]
            if len(fo) >= 3 and len(fs) >= 3:
                detail += ', and passed CI first time %s and %s of the time' % (
                    _pct(sum(fo) / len(fo)), _pct(sum(fs) / len(fs)))
            detail += '. Use /model sonnet for fixes and small features.'
            tips.append(dict(kind='tip', area='models', title='Try Sonnet for small and medium jobs', detail=detail))

    # Context: how much each main-session reply re-reads. Subagents are apart: one task that runs a lot of
    # them can move the average, and starting a new session does nothing about that.
    role = lambda rows, name: [r for r in rows if r['role'] == name]
    ctx = lambda rows: sum(context(r) for r in rows) / replies(rows) if replies(rows) else None
    main0, sub0 = role(w0, 'main'), role(w0, 'subagent')
    x0, x1 = ctx(main0), ctx(role(w1, 'main'))
    if x0 and x0 >= 150_000:
        reread = sum(r['cache_read'] * PRICES[r['model']][2] for r in main0 if r['model'] in PRICES) / 1e6
        detail = 'Each main-session reply read %s tokens on average in the last 7 days%s.' % (
            _tok(x0), ' (%s the week before)' % _tok(x1) if x1 else '')
        if c0:
            detail += ' Re-reading it was %s of Claude spend.' % _pct(reread / c0)
        detail += ' Start a new session, or /clear, for each new task.'
        tips.append(dict(kind='tip', area='context', title='Keep sessions to one task each', detail=detail))
    elif x0 and x1 and x0 < 0.8 * x1:
        trends.append(dict(kind='trend', area='context', title='Leaner sessions this week',
                           detail='Each main-session reply read %s tokens on average, down from %s the week before.' % (
                               _tok(x0), _tok(x1))))
    s0, s1, n = ctx(sub0), ctx(role(w1, 'subagent')), replies(sub0)
    if n >= 50 and s0 >= 150_000 and (not s1 or s0 >= 1.3 * s1):
        detail = 'Each subagent reply read %s tokens on average in the last 7 days%s.' % (
            _tok(s0), ' (%s the week before)' % _tok(s1) if s1 else '')
        ran = [t for t in tasks if t.get('started') and 0 <= age(t['started']) < 7]
        most = max(ran, key=lambda t: t.get('subagent_replies') or 0, default=None)
        if most and (most.get('subagent_replies') or 0) >= n / 2:
            detail += ' %s made %d of the %d.' % (most['task'], most['subagent_replies'], n)
        detail += ' Give each subagent a narrow brief and only the files it needs.'
        tips.append(dict(kind='tip', area='subagents', title='Keep subagents lean', detail=detail))

    # Cache rebuilds: resuming a big session after its cache expired.
    rebuilds = lambda rows: sum(r['rebuilds'] for r in rows)
    rebuild_cost = sum(r['rebuild_tokens'] * PRICES[r['model']][0] * CACHE_WRITE_1H
                       for r in w0 if r['model'] in PRICES) / 1e6
    if rebuilds(w0) >= 3 and rebuild_cost >= 1:
        tips.append(dict(kind='tip', area='rebuilds', title='Start fresh after a break instead of resuming', detail=(
            '%d cache rebuilds cost %s in the last 7 days (%d the week before). The cache expires after an idle '
            'hour, so after a break start a new session, or /compact before you step away.' % (
                rebuilds(w0), _usd(rebuild_cost), rebuilds(w1)))))

    # CI: first-time passes on recent tasks against earlier ones.
    with_ci = [t for t in tasks if t.get('shipped') and t.get('ci_first_pass') is not None]
    recent = [t for t in with_ci if age(t['shipped']) < 14]
    earlier = [t for t in with_ci if age(t['shipped']) >= 14]
    if len(recent) >= 4 and len(earlier) >= 4:
        rate = lambda ts: sum(t['ci_first_pass'] for t in ts) / len(ts)
        pr, pe = rate(recent), rate(earlier)
        if pr <= pe - 0.1:
            failed = [t['task'] for t in recent if not t['ci_first_pass']]
            tips.append(dict(kind='tip', area='ci', title='CI is failing more often on the first push', detail=(
                '%d of %d tasks shipped in the last 14 days passed CI first time, against %s before (missed: %s). '
                'Ask Claude to run the CI checks before pushing.' % (sum(t['ci_first_pass'] for t in recent), len(recent), _pct(pe), ', '.join(failed[:3])))))
        elif pr >= pe + 0.1:
            trends.append(dict(kind='trend', area='ci', title='CI passing first time more often', detail=(
                '%s of tasks shipped in the last 14 days passed CI first time, up from %s before.' % (
                    _pct(pr), _pct(pe)))))

    # Rework: shipped work whose files soon needed a fix. Counts tasks, because one fix can touch several
    # tasks' files and adding the commits up would count it more than once. Judges only tasks that have had
    # their full 14 days: a newer one has had no time to need a fix, and would make recent work look better.
    recent = [t for t in tasks if t.get('shipped') and 14 <= age(t['shipped']) < 42 and t.get('rework') is not None]
    reworked = sorted((t for t in recent if t['rework']), key=lambda t: -t['rework'])
    if sum(t['rework'] for t in reworked) >= 5:
        worst = reworked[0]
        tips.append(dict(kind='tip', area='rework', title='Ask for tests on the tricky part up front', detail=(
            '%d of %d tasks shipped two to six weeks ago had a fix touch the same files within 14 days, most %s (%d). '
            'Ask Claude to test the risky part before it builds.' % (
                len(reworked), len(recent), worst['task'], worst['rework']))))

    # Tools: a big swing in how much one is used.
    for tool in ('Claude Code', 'Codex', 'Antigravity', 'opencode'):
        rows = [r for r in daily if r['tool'] == tool]
        a, b = replies(window(rows, 0, 7)), replies(window(rows, 7, 14))
        if max(a, b) >= 100 and b and (a >= 2 * b or b >= 2 * a):
            trends.append(dict(kind='trend', area='tools', title='%s use %s' % (
                tool, 'up %sx' % ('%.1f' % (a / b) if a < 10 * b else '%.0f' % (a / b)) if a > b else 'down %s' % _pct(1 - a / b)), detail=(
                '%d calls in the last 7 days, against %d the week before.' % (a, b))))

    # The week's biggest task, when it stands well clear of the usual.
    costed = [all_in(t) for t in tasks if t.get('shipped') and all_in(t)]
    this_week = [t for t in tasks if t.get('started') and age(t['started']) < 7 and all_in(t)]
    if costed and this_week:
        big, usual = max(this_week, key=all_in), median(costed)
        if all_in(big) >= 2 * usual:
            trends.append(dict(kind='trend', area='tasks', title='Biggest task this week: %s' % big['task'], detail=(
                '"%s" cost %s, about %.0f times your median task (%s).' % (
                    big['title'], _usd(all_in(big)), all_in(big) / usual, _usd(usual)))))

    return dict(through=end, items=(tips + trends)[:8])


def unpriced(rows):
    """Models whose calls add up as $0 for want of a price, which reads as a cheap week: any Claude model with no entry
    in PRICES, and any opencode model that isn't free, has no recorded cost and has no price here. refresh.sh raises a
    notification naming them. Odd names are left out: these go into an AppleScript string."""
    def missing(r):
        if r['tool'] == 'opencode':
            return r.get('unpriced')
        return r['model'].startswith('claude-') and r['model'] not in PRICES
    return sorted({r['model'] for r in rows if re.match(r'[\w.:-]+$', r['model'] or '') and missing(r)})


def refresh_stamp(now):
    """out/meta.json: when this ingest ran. The page shows it as "Last updated", so a
    refresh that found no new usage still shows it ran."""
    return dict(refreshed=now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))


def build():
    claude = load_claude()
    codex_rows, codex_sessions = load_codex()
    saved_folders = {}
    if os.path.exists(FOLDERS_FILE):
        with open(FOLDERS_FILE) as f:
            saved_folders = json.load(f)
    agy_rows, agy_folders, agy_stats = load_antigravity(saved_folders)
    gemini_rows = agy_rows + load_gemini_cli()
    saved_calls = []
    if os.path.exists(OPENCODE_FILE):
        with open(OPENCODE_FILE) as f:
            saved_calls = json.load(f)
    opencode_rows, opencode_calls = load_opencode(saved_calls)
    all_commits, main_commits = load_git()
    prs, issues, runs = load_github()

    prs_by_num = {p['number']: p for p in prs}
    issues_by_num = {i['number']: i for i in issues}
    idx = branch_index(prs)
    ci_runs = [r for r in runs if r.get('workflowName') == 'CI']
    replies, results, tool_uses = claude['replies'], claude['results'], claude['tool_uses']
    reply_by_id = {r['id']: r for r in replies}

    # Anchors: moments a session committed, opened or acted on a PR.
    anchors = defaultdict(list)
    commit_cmds, tests, reviews = [], [], []
    for tid, tu in tool_uses.items():
        cmd = tu.get('command')
        r = reply_by_id[tu['reply']]
        if not cmd or r['project'] != SABLE:
            continue
        res = results.get(tid) or {}
        ts, text = res.get('ts') or r['ts'], res.get('text', '')
        if TEST_RE.search(cmd):
            tests.append(dict(reply=r['id'], failed=bool(res.get('error') or FAIL_RE.search(text))))
        reviewers = review_tools(cmd)
        if reviewers:
            reviews.append(dict(reply=r['id'], reviewer=reviewers[0], all=reviewers))
        if COMMIT_RE.search(cmd) and res and not res.get('error'):
            commit_cmds.append(dict(session=r['session'], ts=ts, elsewhere=commits_elsewhere(cmd)))
        for n in GH_PR_RE.findall(cmd):
            anchors[r['session']].append((ts, 'PR #' + n))
        if 'gh pr create' in cmd:
            for n in PR_URL_RE.findall(text):
                anchors[r['session']].append((ts, 'PR #' + n))
    pr_nums = set(prs_by_num)
    commit_anchors, commit_task = anchor_commits(commit_cmds, all_commits, pr_nums)
    for session, at, key in commit_anchors:
        anchors[session].append((at, key))
    first_link = set()
    for pl in sorted(claude['pr_links'], key=lambda p: p['ts'] or datetime.min.replace(tzinfo=timezone.utc)):
        if pl['ts'] and (pl['session'], pl['pr']) not in first_link:
            first_link.add((pl['session'], pl['pr']))
            anchors[pl['session']].append((pl['ts'], 'PR #%d' % pl['pr']))
    for v in anchors.values():
        v.sort(key=lambda a: a[0])

    def task_of(session, branch, at):
        if branch not in MAIN_BRANCHES:
            n = pr_for_branch(idx, branch, at)
            if n:
                return 'PR #%d' % n
        key = anchor_task(anchors, session, at)
        if key:
            return key
        if branch not in MAIN_BRANCHES and not re.match(r'^(worktree-|agent-)', branch):
            return 'Branch ' + branch
        return None

    # Tasks come from Sable's git and GitHub, so only Sable work has them.
    for r in replies:
        r['task'] = task_of(r['session'], r['branch'], r['ts']) if r['project'] == SABLE else None
        r['cost'] = cost(r['model'], r['usage'])
    for c in codex_rows:
        c['task'] = task_of(None, c['branch'], c['ts']) if c['project'] == SABLE else None
    # Antigravity: the branch or PR its own commands named, else, for a review run, the task of the
    # Claude Code reply that launched it with agy --print.
    launches = sorted((reply_by_id[e['reply']]['ts'], reply_by_id[e['reply']]['task']) for e in reviews
                      if 'agy' in e['all'] and reply_by_id[e['reply']]['task'])
    starts = {}
    for g in agy_rows:
        starts[g['session']] = min(g['ts'], starts.get(g['session'], g['ts']))
    for g in gemini_rows:
        g['task'] = None
        if g['project'] == SABLE:
            g['task'] = antigravity_task(g.get('signals') or [], g['ts'], idx, pr_nums)
            if not g['task'] and g['tool'] == 'Antigravity' and g['role'] == 'review':
                g['task'] = launched_by(launches, starts[g['session']])

    # Cache rebuilds: a main-thread reply, not a session's first, that rewrote most of its context.
    by_session = defaultdict(list)
    for r in replies:
        if not r['sidechain']:
            by_session[r['session']].append(r)
    for rs in by_session.values():
        for i, r in enumerate(rs):
            written = r['usage']['cw5'] + r['usage']['cw1h']
            r['rebuild'] = i > 0 and written >= REBUILD_MIN and written >= 0.5 * context(r['usage'])

    # Prompts belong to the task of the next main-thread reply in their session.
    prompt_task, prompts_by_session = Counter(), Counter()
    for p in claude['prompts']:
        prompts_by_session[p['session']] += 1
        nxt = next((r for r in by_session.get(p['session'], []) if r['ts'] >= p['ts']), None)
        if nxt and nxt['task']:
            prompt_task[nxt['task']] += 1

    # ---- daily
    daily = defaultdict(lambda: dict(replies=0, cost_usd=0.0, rebuilds=0, rebuild_tokens=0, **zero()))
    for r in replies:
        key = (local_day(r['ts']), 'Claude Code', r['model'], 'subagent' if r['sidechain'] else 'main', bool(r['task']),
               r['project'], '', '')
        row = daily[key]
        row['replies'] += 1
        add(row, r['usage'])
        row['cost_usd'] += r['cost'] or 0
        if r.get('rebuild'):
            row['rebuilds'] += 1
            row['rebuild_tokens'] += r['usage']['cw5'] + r['usage']['cw1h']
    # Codex calls that don't name their model are priced as the day's busiest named Codex model.
    codex_day = defaultdict(Counter)
    for c in codex_rows:
        if est_price(c['model']):
            codex_day[local_day(c['ts'])][c['model']] += sum(c['usage'][k] for k in ('input', 'cache_read', 'output'))
    for c in codex_rows:
        top = codex_day.get(local_day(c['ts']))
        c['est'] = est_cost(c['model'], c['usage'], top.most_common(1)[0][0] if top else 'gpt-5.6-sol',
                            local_day(c['ts']))
    for g in gemini_rows:
        g['est'] = est_cost(g['model'], g['usage'], day=local_day(g['ts']))
    for c in codex_rows:
        row = daily[(local_day(c['ts']), 'Codex', c['model'], c['role'], bool(c['task']), c['project'], '', '')]
        row['replies'] += 1
        add(row, c['usage'])
        row['est_cost_usd'] = row.get('est_cost_usd', 0.0) + (c['est'] or 0)
    cloud = load_cloud()
    for c in cloud:  # whole days from the cloud, so no task, rebuilds or per-call detail
        row = daily[(c['day'], 'Claude Code', norm_model(c['model']), 'main', False, c['project'], '', '')]
        row['replies'] += c['replies']
        add(row, c['usage'])
        row['cost_usd'] += cost(c['model'], c['usage']) or 0
    for g in gemini_rows:
        row = daily[(local_day(g['ts']), g['tool'], g['model'], g['role'], bool(g['task']), g['project'],
                     g.get('mode') or '', g.get('effort') or '')]
        row['replies'] += 1
        add(row, g['usage'])
        row['est_cost_usd'] = row.get('est_cost_usd', 0.0) + (g['est'] or 0)
    for o in opencode_rows:
        o['est'] = o['cost'] if o['cost'] is not None else est_cost(o['model'], o['usage'], day=local_day(o['ts']))
        row = daily[(local_day(o['ts']), 'opencode', o['model'], o['role'], False, o['project'], '', '')]
        row['replies'] += 1
        add(row, o['usage'])
        row['est_cost_usd'] = row.get('est_cost_usd', 0.0) + (o['est'] or 0)
        if o['est'] is None:
            row['unpriced'] = row.get('unpriced', 0) + 1
    daily_rows = []
    for (day, tool, model, role, attributed, project, mode, effort), row in sorted(daily.items()):
        row = dict(row)
        row['cost_usd'] = round(row['cost_usd'], 4) if tool == 'Claude Code' else None
        if tool != 'Claude Code':
            row['est_cost_usd'] = round(row.get('est_cost_usd', 0.0), 4)
        extra = dict(mode=mode, effort=effort or None) if tool == 'Antigravity' else {}
        daily_rows.append(dict(day=day, tool=tool, model=model, role=role, attributed=attributed, project=project,
                               **extra, **row))

    # ---- tasks
    acc = defaultdict(lambda: dict(
        usage=zero(), codex=zero(), codex_review=zero(), gemini=zero(), gemini_review=zero(), cost=0.0, codex_cost=0.0, gemini_cost=0.0, out_by_model=Counter(), replies=0,
        subagent=0, tools=0, tests=0, test_fail=0, reviews=0, times=[], sessions=set()))
    for r in replies:
        if not r['task']:
            continue
        a = acc[r['task']]
        add(a['usage'], r['usage'])
        a['cost'] += r['cost'] or 0
        a['out_by_model'][r['model']] += r['usage']['output']
        a['replies'] += 1
        a['subagent'] += r['sidechain']
        a['tools'] += r['tools']
        a['times'].append(r['ts'])
        a['sessions'].add(r['session'])
    for c in codex_rows:
        if not c['task']:
            continue
        a = acc[c['task']]
        a['codex_cost'] += c['est'] or 0
        if c['role'] == 'review':
            add(a['codex_review'], c['usage'])
            continue
        add(a['codex'], c['usage'])
        if c['role'] == 'agent':
            a['out_by_model'][c['model']] += c['usage']['output']
            a['times'].append(c['ts'])
    for g in gemini_rows:  # Gemini models only: Antigravity can run Claude too
        if not g['task'] or not g['model'].startswith('gemini'):
            continue
        a = acc[g['task']]
        a['gemini_cost'] += g['est'] or 0
        if g['role'] == 'review':
            add(a['gemini_review'], g['usage'])
            continue
        add(a['gemini'], g['usage'])
        a['out_by_model'][g['model']] += g['usage']['output']
        a['times'].append(g['ts'])
    for e in tests:
        task = reply_by_id[e['reply']]['task']
        if task:
            acc[task]['tests'] += 1
            acc[task]['test_fail'] += e['failed']
    for e in reviews:
        task = reply_by_id[e['reply']]['task']
        if task:
            acc[task]['reviews'] += 1

    main_by_task = defaultdict(list)
    for c in main_commits:
        main_by_task[task_for_commit(c['subject'], c['short'], pr_nums)].append(c)

    task_rows = []
    for key, a in acc.items():
        kind, _, ident = key.partition(' ')
        shas = {c['sha'] for c in main_by_task.get(key, [])}
        files = {f for c in main_by_task.get(key, []) for f in c['files']}
        title, url, state, lines, commits, shipped = ident, None, None, None, None, None
        task_ci = []
        if kind == 'PR':
            p = prs_by_num.get(int(ident[1:]))
            if p:
                title, url, state = p['title'], p['url'], p['state'].lower()
                lines = (p.get('additions') or 0) + (p.get('deletions') or 0)
                commits = p.get('commit_count')
                shipped = parse_ts(p.get('mergedAt'))
                start = parse_ts(p['createdAt']) - timedelta(days=2)
                end = parse_ts(p.get('closedAt') or p.get('mergedAt')) or datetime.now(timezone.utc)
                task_ci = [r for r in ci_runs if r['headBranch'] == p['headRefName']
                           and start <= parse_ts(r['createdAt']) <= end + timedelta(hours=1)]
                shas |= {r['headSha'] for r in task_ci}
        else:
            mc = main_by_task.get(key, [])
            if kind == 'Issue':
                i = issues_by_num.get(int(ident[1:]))
                title, url = (i['title'], i['url']) if i else (key, None)
            elif kind == 'Commit' and mc:
                title = mc[0]['subject']
            elif kind == 'Branch':
                title, state = ident, 'no PR'
            if mc:
                state = state or 'committed'
                lines = sum(c['lines'] for c in mc)
                commits = len(mc)
                shipped = max(c['at'] for c in mc)
                url = url or 'https://github.com/%s/commit/%s' % (REPO_SLUG, mc[-1]['sha'])
                task_ci = [r for r in ci_runs if r['headSha'] in shas]
            elif kind == 'Commit':
                title = next((c['subject'] for c in all_commits if c['short'] == ident), key)
                state = 'unmerged'
        cycles, cycle_fail, first_pass = ci_summary(task_ci)
        times = sorted(a['times'])
        active = sum(min((b - x).total_seconds(), 300) for x, b in zip(times, times[1:])) / 60
        agent_out = a['out_by_model']
        primary, share = None, None
        if agent_out and sum(agent_out.values()):
            primary, top = agent_out.most_common(1)[0]
            share = round(top / sum(agent_out.values()), 3)
        u = a['usage']
        task_rows.append(dict(
            task=key, title=title, kind=kind, url=url, type=conv_type(title) if kind != 'Branch' else
            (ident.split('/')[0] if ident.split('/')[0] in CONV_TYPES else 'other'),
            state=state, lines=lines, size=size_bucket(lines), commits=commits,
            started=local_day(times[0]) if times else None,
            shipped=local_day(shipped) if shipped else None,
            shipped_at=local_time(shipped) if shipped else None,
            primary_model=primary, primary_share=share,
            models=', '.join(m for m, _ in agent_out.most_common()),
            cost_usd=round(a['cost'], 4), replies=a['replies'], subagent_replies=a['subagent'],
            prompts=prompt_task.get(key, 0), tool_calls=a['tools'],
            test_runs=a['tests'], test_failures=a['test_fail'], review_runs=a['reviews'],
            ci_cycles=cycles, ci_failures=cycle_fail, ci_first_pass=first_pass,
            rework=rework_count(files, shipped, main_commits, own=shas) if shipped else None,
            active_minutes=round(active, 1), sessions=len(a['sessions']),
            input=u['input'], cache_write=u['cw5'] + u['cw1h'], cache_read=u['cache_read'],
            output=u['output'], thinking=u['thinking'],
            avg_context=round(context(u) / a['replies']) if a['replies'] else None,
            codex_tokens=sum(a['codex'][k] for k in ('input', 'cw5', 'cache_read', 'output')),
            codex_review_tokens=sum(a['codex_review'][k] for k in ('input', 'cw5', 'cache_read', 'output')),
            gemini_tokens=sum(a['gemini'][k] for k in ('input', 'cw5', 'cache_read', 'output')),
            gemini_review_tokens=sum(a['gemini_review'][k] for k in ('input', 'cw5', 'cache_read', 'output')),
            codex_cost_usd=round(a['codex_cost'], 4), gemini_cost_usd=round(a['gemini_cost'], 4),
        ))
    task_rows.sort(key=lambda t: (t['started'] or '', t['task']), reverse=True)


    prices = price_rows()

    os.makedirs(OUT, exist_ok=True)
    previous = os.path.join(OUT, 'daily.json')
    if os.path.exists(previous) and '--allow-shrink' not in sys.argv:
        with open(previous) as f:
            lost = shrunk_days(json.load(f), daily_rows)
        if lost:
            raise RuntimeError('Not writing out/: %d day(s) now hold fewer tokens than the last snapshot, '
                               'so some logs have gone missing. First: %s. Find the logs, or rerun with '
                               '--allow-shrink to accept the loss.' % (
                                   len(lost), ', '.join('%s %s %d->%d' % x for x in lost[:4])))
    datasets = dict(daily=daily_rows, tasks=task_rows, prices=prices)
    for name, rows in datasets.items():
        with open(os.path.join(OUT, name + '.json'), 'w') as f:
            json.dump(rows, f, separators=(',', ':'))
    with open(OPENCODE_FILE, 'w') as f:
        json.dump(opencode_calls, f, indent=0, sort_keys=True)
    with open(FOLDERS_FILE, 'w') as f:
        json.dump(agy_folders, f, indent=0, sort_keys=True)
    # The last 30 days: the window both Claude Code and Codex logs fully cover.
    since = replies[-1]['ts'] - timedelta(days=30)
    waveform = build_waveform(replies, codex_rows, since, agy_rows, main_commits=main_commits,
                              opencode_rows=opencode_rows)
    with open(os.path.join(OUT, 'waveform.json'), 'w') as f:
        json.dump(waveform, f, separators=(',', ':'))
    print('  out/waveform.json  %d calls since %s  %d KB' % (
        len(waveform['rows']), local_day(since), os.path.getsize(os.path.join(OUT, 'waveform.json')) // 1024))
    tips = insights(daily_rows, task_rows)
    with open(os.path.join(OUT, 'insights.json'), 'w') as f:
        json.dump(tips, f, indent=1)
    print('  out/insights.json  %d tips and trends through %s' % (len(tips['items']), tips['through']))
    stamp = refresh_stamp(datetime.now(timezone.utc))
    stamp['unpriced'] = unpriced(daily_rows)
    with open(os.path.join(OUT, 'meta.json'), 'w') as f:
        json.dump(stamp, f)
    print('  out/meta.json  refreshed %s' % stamp['refreshed'])
    if stamp['unpriced']:
        print('No price for %s, so counted as $0. Add to PRICES in ingest.py.' % ', '.join(stamp['unpriced']))

    # ---- summary for the terminal
    total = sum(r['cost'] or 0 for r in replies)
    attributed = sum(r['cost'] or 0 for r in replies if r['task'])
    no_pr = Counter(r['branch'] for r in replies
                    if r['project'] == SABLE and r['task'] is None and r['branch'] not in MAIN_BRANCHES)
    print('Claude: %d files, %d replies, %s to %s, $%.2f API-equivalent, %.0f%% attributed to tasks' % (
        claude['files'], len(replies), local_day(replies[0]['ts']), local_day(replies[-1]['ts']),
        total, 100 * attributed / total if total else 0))
    print('Prompts: %d   Compactions: %d   Commit commands matched: %d/%d' % (
        len(claude['prompts']), len(claude['compactions']), len(commit_task), len(commit_cmds)))
    if cloud:
        print('Claude cloud sessions (imported): %d days, %d replies, $%.2f API-equivalent' % (
            len(cloud), sum(c['replies'] for c in cloud), sum(cost(c['model'], c['usage']) or 0 for c in cloud)))
    print('Codex: %d sessions, %d calls' % (codex_sessions, len(codex_rows)))
    placed = sum(agy_stats[k] for k in ('by folder', 'by log', 'by request'))
    print('Antigravity: %d Sable conversations (%d by folder, %d by agy log, %d by request), %d in other '
          'projects, %d calls%s' % (
              placed, agy_stats['by folder'], agy_stats['by log'], agy_stats['by request'], agy_stats['other'],
              len(agy_rows), ', %d unreadable' % agy_stats['unreadable'] if agy_stats['unreadable'] else ''))
    print('opencode: %d calls' % len(opencode_rows))
    print('Gemini CLI: %d replies' % (len(gemini_rows) - len(agy_rows)))
    calls = Counter()
    for row in daily_rows:
        calls[row['project']] += row['replies']
    print('Projects (calls): ' + ', '.join('%s %d' % kv for kv in calls.most_common()))
    print('Tasks: %d   Daily rows: %d' % (len(task_rows), len(daily_rows)))
    if no_pr:
        print('Unattributed branches:', ', '.join('%s (%d)' % kv for kv in no_pr.most_common(8)))
    for name, rows in datasets.items():
        print('  out/%s.json  %d rows  %d KB' % (name, len(rows), os.path.getsize(os.path.join(OUT, name + '.json')) // 1024))
    for item in tips['items']:
        print('%s: %s. %s' % (item['kind'].capitalize(), item['title'], item['detail']))


if __name__ == '__main__':
    try:
        build()
    except RuntimeError as e:
        sys.exit(str(e))
