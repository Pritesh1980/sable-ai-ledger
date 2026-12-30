"""Unit tests for the pure parts of ingest.py: run with `python3 -m unittest -v`."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import ingest as ing


def t(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class Cost(unittest.TestCase):
    def test_normalises_model_ids(self):
        self.assertEqual(ing.norm_model('claude-haiku-4-5-20251001'), 'claude-haiku-4-5')
        self.assertEqual(ing.norm_model('claude-opus-5-5[1m]'), 'claude-opus-5-5')
        self.assertEqual(ing.norm_model('gpt-6-sol'), 'gpt-6-sol')

    def test_cost_prices_each_token_kind_at_its_own_rate(self):
        m = 1_000_000
        u = dict(input=m, cw5=m, cw1h=m, cache_read=m, output=m, thinking=0)
        # Opus 5.5: input 4 + 5-min write 5 + 1-hour write 8 + read 0.20 + output 20
        self.assertAlmostEqual(ing.cost('claude-opus-5-5', u), 37.20)
        # Sonnet 5.5: 2 + 2.5 + 4 + 0.10 + 10
        self.assertAlmostEqual(ing.cost('claude-sonnet-5-5', u), 18.60)
        # The 5.6 models kept those prices.
        self.assertAlmostEqual(ing.cost('claude-opus-5-6', u), 37.20)
        self.assertAlmostEqual(ing.cost('claude-sonnet-5-6', u), 18.60)

    def test_unknown_model_has_no_cost(self):
        self.assertIsNone(ing.cost('gpt-6-sol', dict(input=1, cw5=0, cw1h=0, cache_read=0, output=1)))


class Usage(unittest.TestCase):
    def test_splits_cache_writes_by_ttl(self):
        u = ing.usage_of({
            'input_tokens': 2, 'cache_creation_input_tokens': 10, 'cache_read_input_tokens': 5,
            'output_tokens': 7, 'output_tokens_details': {'thinking_tokens': 3},
            'cache_creation': {'ephemeral_5m_input_tokens': 4, 'ephemeral_1h_input_tokens': 6},
        })
        self.assertEqual(u, dict(input=2, cw5=4, cw1h=6, cache_read=5, output=7, thinking=3))

    def test_writes_without_ttl_breakdown_count_as_5_minute(self):
        u = ing.usage_of({'input_tokens': 1, 'cache_creation_input_tokens': 9, 'output_tokens': 1})
        self.assertEqual((u['cw5'], u['cw1h']), (9, 0))

    def test_repeated_lines_of_one_message_merge_by_max(self):
        a = dict(input=2, cw5=10, cw1h=0, cache_read=5, output=1, thinking=0)
        b = dict(input=2, cw5=10, cw1h=0, cache_read=5, output=40, thinking=12)
        self.assertEqual(ing.merge_usage(a, b)['output'], 40)
        self.assertEqual(ing.merge_usage(a, b)['thinking'], 12)


class Prompts(unittest.TestCase):
    def ev(self, content, **kw):
        return {'type': 'user', 'message': {'content': content}, **kw}

    def test_typed_prompt_counts(self):
        self.assertTrue(ing.is_human_prompt(self.ev('fix the header', origin={'kind': 'human'})))
        self.assertTrue(ing.is_human_prompt(self.ev('all sounds good')))

    def test_machine_messages_do_not_count(self):
        self.assertFalse(ing.is_human_prompt(self.ev([{'type': 'tool_result', 'tool_use_id': 'x'}])))
        self.assertFalse(ing.is_human_prompt(self.ev('<system-reminder>hi</system-reminder>')))
        self.assertFalse(ing.is_human_prompt(self.ev('done', origin={'kind': 'task-notification'})))
        self.assertFalse(ing.is_human_prompt(self.ev('You are a reviewer', isSidechain=True)))
        self.assertFalse(ing.is_human_prompt(self.ev('This session is being continued from a previous one')))


class Codex(unittest.TestCase):
    def test_deltas_from_cumulative_totals_including_a_reset(self):
        totals = [
            {'input_tokens': 100, 'cached_input_tokens': 60, 'output_tokens': 10, 'reasoning_output_tokens': 2},
            {'input_tokens': 100, 'cached_input_tokens': 60, 'output_tokens': 10, 'reasoning_output_tokens': 2},
            {'input_tokens': 250, 'cached_input_tokens': 200, 'output_tokens': 30, 'reasoning_output_tokens': 5},
            {'input_tokens': 40, 'cached_input_tokens': 0, 'output_tokens': 5, 'reasoning_output_tokens': 0},
        ]
        d = ing.codex_deltas(totals)
        self.assertEqual(len(d), 3)  # the repeated total adds nothing
        self.assertEqual(d[0], dict(input=40, cw5=0, cw1h=0, cache_read=60, output=10, thinking=2))
        self.assertEqual(d[1], dict(input=10, cw5=0, cw1h=0, cache_read=140, output=20, thinking=3))
        self.assertEqual(d[2]['input'], 40)  # a drop means a fresh context: take the total as is

    def test_finds_plain_and_compressed_logs_in_every_folder_once(self):
        with tempfile.TemporaryDirectory() as root:
            live, archived = os.path.join(root, 'sessions', '2026', '07'), os.path.join(root, 'archived_sessions')
            os.makedirs(live), os.makedirs(archived)
            for folder, name in [(live, 'rollout-a.jsonl'), (live, 'rollout-b.jsonl.zst'),
                                 (archived, 'rollout-c.jsonl.zst'), (archived, 'rollout-a.jsonl.zst'),
                                 (live, 'notes.txt')]:
                open(os.path.join(folder, name), 'w').close()
            found = ing.codex_files([os.path.join(root, 'sessions'), archived])
            names = sorted(os.path.basename(p) for p in found)
            # rollout-a is in both folders: the plain copy wins, and it is read once
            self.assertEqual(names, ['rollout-a.jsonl', 'rollout-b.jsonl.zst', 'rollout-c.jsonl.zst'])

    @unittest.skipUnless(shutil.which('zstd'), 'zstd not installed')
    def test_reads_zstd_compressed_logs(self):
        with tempfile.TemporaryDirectory() as root:
            plain = os.path.join(root, 'rollout.jsonl')
            with open(plain, 'w') as f:
                f.write('{"type": "session_meta"}\nnot json\n\n{"type": "turn_context"}\n')
            subprocess.run(['zstd', '-q', '--rm', plain], check=True)
            rows = list(ing.iter_jsonl(plain + '.zst'))
            self.assertEqual([r['type'] for r in rows], ['session_meta', 'turn_context'])

    def test_roles(self):
        self.assertEqual(ing.codex_role({'originator': 'codex_exec', 'source': 'exec'}), 'review')
        self.assertEqual(ing.codex_role({'thread_source': 'guardian_review', 'source': {'subagent': {'other': 'guardian'}}}), 'auto-review')
        self.assertEqual(ing.codex_role({'originator': 'Codex Desktop', 'source': 'vscode'}), 'agent')


class Attribution(unittest.TestCase):
    def test_branch_maps_to_the_pr_open_at_reply_time(self):
        prs = [
            {'number': 10, 'headRefName': 'feat/x', 'createdAt': '2026-09-01T00:00:00Z', 'closedAt': '2026-09-05T00:00:00Z'},
            {'number': 20, 'headRefName': 'feat/x', 'createdAt': '2026-10-01T00:00:00Z', 'closedAt': None},
        ]
        idx = ing.branch_index(prs)
        self.assertEqual(ing.pr_for_branch(idx, 'feat/x', t('2026-09-03T00:00:00')), 10)
        self.assertEqual(ing.pr_for_branch(idx, 'feat/x', t('2026-09-20T00:00:00')), 20)
        self.assertIsNone(ing.pr_for_branch(idx, 'feat/y', t('2026-09-20T00:00:00')))

    def test_main_branch_reply_goes_to_the_next_anchor_in_its_session(self):
        anchors = {'s1': [(t('2026-10-01T10:30:00'), 'PR #5'), (t('2026-10-01T12:00:00'), 'Commit abc1234')]}
        at = lambda hm: ing.anchor_task(anchors, 's1', t(f'2026-10-01T{hm}:00'))
        self.assertEqual(at('10:00'), 'PR #5')
        self.assertEqual(at('11:00'), 'Commit abc1234')
        self.assertEqual(at('12:20'), 'Commit abc1234')  # just after: looks back 30 minutes
        self.assertIsNone(at('16:00'))
        self.assertIsNone(ing.anchor_task(anchors, 's2', t('2026-10-01T10:00:00')))

    def test_commit_subject_names_its_task(self):
        prs = {87}
        self.assertEqual(ing.task_for_commit('feat(wall): rank rail (#87)', 'e0c490e', prs), 'PR #87')
        # a trailing (#N) that is not a PR closes an issue from a direct commit
        self.assertEqual(ing.task_for_commit('feat(wall): rank rail (#88)', 'e0c490e', prs), 'Issue #88')
        self.assertEqual(ing.task_for_commit('fix(infra): pin base (refs #6)', 'f02212e', prs), 'Issue #6')
        self.assertEqual(ing.task_for_commit('docs: correct install route', 'b89e19c', prs), 'Commit b89e19c')

    def test_commit_command_matches_the_nearest_commit_in_time(self):
        commits = [
            {'sha': 'a' * 40, 'at': t('2026-10-01T10:00:00')},
            {'sha': 'b' * 40, 'at': t('2026-10-01T10:02:00')},
        ]
        self.assertEqual(ing.match_commit(commits, t('2026-10-01T10:01:50'), set())['sha'], 'b' * 40)
        self.assertEqual(ing.match_commit(commits, t('2026-10-01T10:01:50'), {'b' * 40})['sha'], 'a' * 40)
        self.assertIsNone(ing.match_commit(commits, t('2026-10-01T11:00:00'), set()))


class Reviews(unittest.TestCase):
    def test_reviewer_runs_count(self):
        runs = {
            'codex exec --sandbox read-only "Review this diff"': 'codex',
            '/Applications/ChatGPT.app/Contents/Resources/codex exec --sandbox read-only "$(cat p.txt)" > out.txt 2>&1 < /dev/null': 'codex',
            'S=/tmp/x; cd $S && agy --print "$(cat agy.prompt)" > agy.out 2>&1 < /dev/null; echo "exit $?"': 'agy',
            'cd /tmp/x && (nohup agy --print "Review this PR" > a.out 2>&1 &)': 'agy',
            'SP=/tmp/x\ncodex exec --sandbox read-only "Review commit ac396a8"': 'codex',
            'timeout 900 codex exec -C /tmp/x "Review it"': 'codex',
            'git add -A && git commit -q -m "wip" && codex exec --sandbox read-only "Review it"': 'codex',
            'agy -p "Review the plan"': 'agy',
            "codex exec --sandbox read-only - <<'EOF'\nDon't modify files.\nEOF": 'codex',
        }
        for cmd, tool in runs.items():
            self.assertEqual(ing.review_tool(cmd), tool, cmd)

    def test_polls_and_mentions_do_not(self):
        cmds = [
            'pgrep -f "codex exec --skip-git-repo-check" >/dev/null && echo running || echo finished',
            'until ! pgrep -f "codex exec.*PR #130" >/dev/null && ! pgrep -f "agy --print" >/dev/null; do sleep 20; done',
            "ps aux | grep 'codex exec'",
            'pkill -f "codex exec"',
            'kill 48316 48314 2>/dev/null; sleep 1; pgrep -fl "codex exec" | head -3',
            'wc -c /tmp/codex-exec.out; tail -5 /tmp/agy--print.txt',
            "echo '- [Reviewer CLIs](x.md) — agy --print cannot run commands' >> MEMORY.md",
            'git commit -q -m "docs: run codex exec before merging"',
            "cat > notes.md <<'EOF'\ncodex exec --sandbox read-only \"x\"\nEOF\nls",
            'codex --version',
            'grep -n "agy --print" CLAUDE.md',
            '# codex exec later\nls',
        ]
        for cmd in cmds:
            self.assertIsNone(ing.review_tool(cmd), cmd)


class ReviewTools(unittest.TestCase):
    def test_one_command_can_launch_both_reviewers(self):
        cmd = ('S=/tmp/x\n(timeout 900 codex exec "Review" < /dev/null > $S/c.txt 2>&1) &\n'
               '(timeout 900 agy --print "$P2" < /dev/null > $S/a.txt 2>&1) &\nwait')
        self.assertEqual(ing.review_tools(cmd), ['codex', 'agy'])
        self.assertEqual(ing.review_tool(cmd), 'codex')
        self.assertEqual(ing.review_tools('git status'), [])


class OtherRepoCommits(unittest.TestCase):
    def setUp(self):
        patches = [mock.patch.object(ing, 'HOME', '/Users/me'),
                   mock.patch.object(ing, 'REPO', '/Users/me/code/tattoo-app')]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_commits_into_another_repo_under_code(self):
        cmds = [
            'cd ~/code/ai-usage && git commit -q -m "feat: x"',
            'cd $HOME/code/ai-usage && git add -A && git commit -m x',
            'cd "${HOME}/code/ai-usage"; git commit -m x',
            "cd /Users/me/code/ai-usage\ngit commit -F - <<'EOF'\nfeat: x\nEOF",
            'git -C ~/code/ai-usage commit -m x',
            'cd /Users/me/code/tattoo-app && git -C /Users/me/code/book commit -m x',
            'cd ../ai-usage && git commit -m x',
        ]
        for cmd in cmds:
            self.assertTrue(ing.commits_elsewhere(cmd), cmd)

    def test_commits_in_sable_and_its_worktrees(self):
        cmds = [
            'git commit -m "fix: x"',
            'cd /Users/me/code/tattoo-app && git commit -m x',
            'cd ~/code/tattoo-app/.worktrees/fix-101 && git commit -m x',
            'cd /Users/me/code/tattoo-app/.claude/worktrees/artist-refs; git add x && git commit -m y',
            'git -C /Users/me/code/tattoo-app status && git commit -m x',
            'cd ~/code/ai-usage && python3 ingest.py; cd /Users/me/code/tattoo-app && git commit -m x',
            'cd $S && git commit -m x',
            'git commit -m "docs: cd ~/code/ai-usage first"',
            'cd /private/tmp/scratch && git commit -m x',
            # worktrees kept beside the repo, as `git worktree add ../tattoo-app-radar`
            'cd /Users/me/code/tattoo-app-radar && git add -A && git commit -m x',
            'git -C ~/code/tattoo-app-concepts commit -m x',
        ]
        for cmd in cmds:
            self.assertFalse(ing.commits_elsewhere(cmd), cmd)


class CommitAnchors(unittest.TestCase):
    def test_a_commit_in_another_repo_claims_no_sable_commit(self):
        commits = [{'sha': 'a' * 40, 'short': '2e5c7eb', 'at': t('2026-10-24T10:00:30'),
                    'subject': 'fix(sync): preserve delete ordering across pulls'}]
        cmds = [dict(session='s1', ts=t('2026-10-24T10:00:00'), elsewhere=True)]
        anchors, commit_task = ing.anchor_commits(cmds, commits, set())
        self.assertEqual(commit_task, {})
        # the anchor stays, with no task, so the work before it is not booked to Sable
        self.assertEqual(anchors, [('s1', t('2026-10-24T10:00:00'), None)])
        self.assertIsNone(ing.anchor_task({'s1': [(t('2026-10-24T10:00:00'), None)]}, 's1', t('2026-10-24T09:40:00')))

    def test_a_sable_commit_command_anchors_its_commit(self):
        commits = [{'sha': 'a' * 40, 'short': '2e5c7eb', 'at': t('2026-10-24T10:00:30'), 'subject': 'fix: x (#88)'}]
        cmds = [dict(session='s1', ts=t('2026-10-24T10:00:00'), elsewhere=False)]
        anchors, commit_task = ing.anchor_commits(cmds, commits, {88})
        self.assertEqual(commit_task, {'a' * 40: 'PR #88'})
        self.assertEqual(anchors, [('s1', t('2026-10-24T10:00:30'), 'PR #88')])


class Classify(unittest.TestCase):
    def test_conventional_type(self):
        self.assertEqual(ing.conv_type('feat(home): add pipeline'), 'feat')
        self.assertEqual(ing.conv_type('chore(deps-dev): bump vite'), 'chore')
        self.assertEqual(ing.conv_type('refactor!: drop v1'), 'refactor')
        self.assertEqual(ing.conv_type('Bump vite'), 'other')

    def test_size_bucket(self):
        self.assertEqual([ing.size_bucket(n) for n in (50, 100, 500, 2000, None)], ['S', 'M', 'L', 'XL', None])


class LocalTime(unittest.TestCase):
    # Tasks shipped on the same day need their time too, so the page can order them.
    def setUp(self):
        self.tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Europe/London'
        time.tzset()

    def tearDown(self):
        if self.tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.tz
        time.tzset()

    def test_local_time_agrees_with_local_day_and_sorts_as_text(self):
        late = t('2026-09-22T23:30:00')  # BST, so the next local day
        self.assertEqual(ing.local_time(late), '2026-09-23T00:30:00')
        self.assertEqual(ing.local_time(late)[:10], ing.local_day(late))
        self.assertEqual(ing.local_time(t('2026-10-29T23:30:00')), '2026-10-29T23:30:00')  # GMT
        stamps = [t('2026-10-29T09:05:00'), t('2026-10-29T17:40:00'), t('2026-10-29T10:00:00')]
        self.assertEqual(sorted(stamps), [s for _, s in sorted((ing.local_time(s), s) for s in stamps)])


class Waveform(unittest.TestCase):
    def test_merges_claude_and_codex_calls_oldest_first_within_the_window(self):
        u = dict(input=1, cw5=10, cw1h=5, cache_read=100, output=7, thinking=0)
        replies = [
            dict(ts=t('2026-10-02T10:00:00'), model='claude-opus-5-5', usage=u, rebuild=True, sidechain=False, task='PR #5'),
            dict(ts=t('2026-08-01T10:00:00'), model='claude-opus-5-5', usage=u, rebuild=False, sidechain=False, task=None),
        ]
        codex = [dict(ts=t('2026-10-01T09:00:00'), model='gpt-6-sol', usage=u, role='review', task=None)]
        w = ing.build_waveform(replies, codex, since=t('2026-09-21T00:00:00'))
        self.assertEqual(w['models'], ['gpt-6-sol', 'claude-opus-5-5'])
        self.assertEqual(w['tasks'], ['PR #5'])
        self.assertEqual(len(w['rows']), 2)  # the August reply is outside the window
        codex_row, claude_row = w['rows']
        # [time, model, tool, context, output, cache write, rebuild, role, task, project, session]
        self.assertEqual(codex_row[1:], [0, 1, 116, 7, 15, 0, 2, -1, 0, -1])
        self.assertEqual(claude_row[1:], [1, 0, 116, 7, 15, 1, 0, 0, 0, -1])

    def test_adds_antigravity_calls_as_tool_2_in_time_order(self):
        u = dict(input=1, cw5=10, cw1h=5, cache_read=100, output=7, thinking=0)
        g = dict(input=40, cw5=0, cw1h=0, cache_read=60, output=3, thinking=0)
        replies = [dict(ts=t('2026-10-02T10:00:00'), model='claude-opus-5-5', usage=u, rebuild=False,
                        sidechain=True, task='PR #5')]
        codex = [dict(ts=t('2026-10-03T09:00:00'), model='gpt-6-sol', usage=u, role='review', task='PR #5')]
        agy = [
            dict(ts=t('2026-10-02T12:00:00'), tool='Antigravity', model='gemini-3.6-flash', role='review', usage=g),
            dict(ts=t('2026-10-01T08:00:00'), tool='Antigravity', model='claude-opus-5-5', role='agent', usage=g),
            dict(ts=t('2026-09-01T08:00:00'), tool='Antigravity', model='gemini-4-argon', role='agent', usage=g),
        ]
        w = ing.build_waveform(replies, codex, since=t('2026-09-21T00:00:00'), agy_rows=agy)
        # The September call is outside the window, so its model never gets an index.
        self.assertEqual(w['models'], ['claude-opus-5-5', 'gemini-3.6-flash', 'gpt-6-sol'])
        self.assertEqual(w['tasks'], ['PR #5'])
        self.assertEqual([r[2] for r in w['rows']], [2, 0, 2, 1])
        self.assertEqual([r[0] for r in w['rows']], sorted(r[0] for r in w['rows']))
        agy_first, claude_row, agy_review, codex_row = w['rows']
        # [time, model, tool, context, output, cache write, rebuild, role, task, project, session]
        self.assertEqual(agy_first[1:], [0, 2, 100, 3, 0, 0, 0, -1, 0, -1])
        self.assertEqual(agy_review[1:], [1, 2, 100, 3, 0, 0, 2, -1, 0, -1])
        self.assertEqual(claude_row[1:], [0, 0, 116, 7, 15, 0, 1, 0, 0, -1])
        self.assertEqual(codex_row[1:], [2, 1, 116, 7, 15, 0, 2, 0, 0, -1])

    def test_antigravity_rows_are_optional(self):
        u = dict(input=1, cw5=0, cw1h=0, cache_read=0, output=1, thinking=0)
        replies = [dict(ts=t('2026-10-02T10:00:00'), model='m', usage=u, sidechain=False)]
        w = ing.build_waveform(replies, [], since=t('2026-09-21T00:00:00'))
        self.assertEqual([r[2] for r in w['rows']], [0])


class Rework(unittest.TestCase):
    def test_counts_later_fixes_to_the_same_source_files(self):
        shipped = t('2026-10-01T00:00:00')
        main = [
            {'sha': '1', 'at': t('2026-10-03T00:00:00'), 'subject': 'fix(ui): header overlap', 'files': ['src/a.js']},
            {'sha': '2', 'at': t('2026-10-25T00:00:00'), 'subject': 'fix(ui): late fix', 'files': ['src/a.js']},
            {'sha': '3', 'at': t('2026-10-04T00:00:00'), 'subject': 'fix(test): flaky', 'files': ['src/test/a.test.js']},
            {'sha': '4', 'at': t('2026-10-04T00:00:00'), 'subject': 'feat(ui): more', 'files': ['src/a.js']},
            {'sha': '5', 'at': t('2026-10-02T00:00:00'), 'subject': 'fix(ui): own follow-up', 'files': ['src/a.js']},
        ]
        n = ing.rework_count({'src/a.js', 'src/test/a.test.js'}, shipped, main, own={'5'})
        self.assertEqual(n, 1)


def varint(n):
    out = bytearray()
    while True:
        b, n = n & 0x7f, n >> 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def pb(*fields):
    """Encode (field number, int | str | bytes) pairs as a protobuf message."""
    out = b''
    for num, v in fields:
        if isinstance(v, int):
            out += varint(num << 3) + varint(v)
        else:
            v = v.encode() if isinstance(v, str) else v
            out += varint(num << 3 | 2) + varint(len(v)) + v
    return out


def generation(exec_id='e1', code=1072, name='Gemini 3.6 Flash (Medium)', slug='gemini-3.6-flash',
               request='Design review of Sable, a tattoo PWA'):
    usage = pb((1, code), (2, 1000), (3, 300), (5, 5000), (9, 200), (10, 100))
    chat = [(1, 'You are Antigravity'), (2, pb((2, 1), (3, '<USER_REQUEST>\n' + request + '\n</USER_REQUEST>'))),
            (17, pb((2, usage))), (19, slug)]
    if name:
        chat.append((21, name))
    return pb((3, pb((28, slug))), (4, exec_id), (1, pb(*chat)))


class Protobuf(unittest.TestCase):
    def test_reads_nested_fields(self):
        msg = pb((1, pb((2, 'x'), (3, 7))), (4, 'y'))
        self.assertEqual(ing.pb_get(msg, 1, 3), 7)
        self.assertEqual(ing.pb_get(msg, 1, 2), b'x')
        self.assertEqual(ing.pb_get(msg, 4), b'y')
        self.assertIsNone(ing.pb_get(msg, 1, 9))
        self.assertEqual(ing.pb_all(pb((2, 'a'), (3, 1), (2, 'b')), 2), [b'a', b'b'])

    def test_garbage_reads_as_nothing(self):
        self.assertIsNone(ing.pb_get(b'\xff\xff\xff', 1))
        self.assertIsNone(ing.pb_get(pb((1, 'plain text, not a message')), 1, 5))
        self.assertIsNone(ing.pb_get(None, 1))


class Antigravity(unittest.TestCase):
    def test_reads_a_generation(self):
        g = ing.antigravity_generation(generation())
        self.assertEqual((g['exec'], g['code'], g['name']), ('e1', 1072, 'Gemini 3.6 Flash (Medium)'))
        self.assertEqual(g['request'], 'Design review of Sable, a tattoo PWA')
        # output includes thinking, as it does for Claude and Codex
        self.assertEqual(g['usage'], dict(input=1000, cw5=0, cw1h=0, cache_read=5000, output=300, thinking=200))

    def test_model_ids_drop_the_effort_level(self):
        m = ing.antigravity_model
        self.assertEqual(m('Gemini 3.6 Flash (Medium)'), 'gemini-3.6-flash')
        self.assertEqual(m('Gemini 4 Argon (High)'), 'gemini-4-argon')
        # Claude through Antigravity uses Claude Code's ids, so the two add up
        self.assertEqual(m('Claude Opus 5.5 (High)'), 'claude-opus-5-5')
        self.assertEqual(m('Foo (a) (b)  '), 'foo-(a)')
        self.assertEqual(m('Foo (a) bar'), 'foo-(a)-bar')
        self.assertEqual(m('Foo (a))'), 'foo-(a))')
        self.assertEqual(m('Foo ()'), 'foo')
        self.assertEqual(m('  (only)  '), '')
        self.assertEqual(m('Gemini   3.6   Flash (Low)'), 'gemini-3.6-flash')

    def test_unnamed_generations_borrow_the_name_seen_for_their_code(self):
        gens = [ing.antigravity_generation(generation(code=1072)),
                ing.antigravity_generation(generation(code=1072, name=None)),
                ing.antigravity_generation(generation(code=1418, name=None, slug='gemini-4-argon-trial'))]
        self.assertEqual(ing.name_models(gens), ['gemini-3.6-flash', 'gemini-3.6-flash', 'gemini-4-argon-trial'])

    def test_sable_folders(self):
        repo = ing.REPO
        yes = [repo, repo + '/.worktrees/fix-101', 'file://' + repo + '/.claude/worktrees/plan-116',
               '/private/tmp/claude-502/' + repo.replace('/', '-') + '/5a21/scratchpad']
        no = ['/Users/someone/code/other', repo + '-old', '/private/tmp/mistry-review']
        self.assertEqual([ing.is_sable_folder(f) for f in yes], [True] * len(yes))
        self.assertEqual([ing.is_sable_folder(f) for f in no], [False] * len(no))

    def test_a_known_folder_decides_and_otherwise_the_request_must_name_sable(self):
        repo = ing.REPO
        self.assertTrue(ing.antigravity_is_sable(repo, 'Review this diff'))
        self.assertFalse(ing.antigravity_is_sable('/Users/someone/code/book', 'Review the Sable diff'))
        self.assertTrue(ing.antigravity_is_sable(None, 'Design/UX review. Sable is a dark tattoo PWA'))
        self.assertFalse(ing.antigravity_is_sable(None, 'Review only this unified diff for races'))
        other = os.path.join(os.path.dirname(repo), 'book')
        self.assertFalse(ing.antigravity_is_sable(None, 'Compare Sable with ' + other + '/src/a.ts'))

    def test_folders_from_cli_logs_and_history(self):
        log = ['I1021 server.go:323] Creating CLI server backend: product=antigravity workspaceDirs=[/a/sable] appDataDir=x',
               'I1021 server.go:1263] Created conversation 980c2d21-2699-48d3-8481-b1a49779ad2c',
               'I1021 server.go:323] Creating CLI server backend: workspaceDirs=[] appDataDir=x',
               'I1021 server.go:1263] Created conversation 11111111-2222-3333-4444-555555555555']
        hist = ['{"display":"hi","workspace":"/a/sable","conversationId":"933d0182-603b-4966-8794-55ea57d89ea1"}',
                '{"display":"/model","workspace":"/a/sable"}', 'not json']
        folders, interactive = ing.antigravity_cli_folders([log], hist)
        self.assertEqual(folders, {'980c2d21-2699-48d3-8481-b1a49779ad2c': '/a/sable',
                                   '933d0182-603b-4966-8794-55ea57d89ea1': '/a/sable'})
        self.assertEqual(interactive, {'933d0182-603b-4966-8794-55ea57d89ea1'})

    def test_reads_a_conversation_database_without_touching_it(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'c0ffee00-0000-0000-0000-000000000000.db')
            con = sqlite3.connect(path)
            con.executescript('create table trajectory_metadata_blob (id text, data blob);'
                              'create table steps (idx integer, metadata blob);'
                              'create table gen_metadata (idx integer, data blob);')
            con.execute('insert into trajectory_metadata_blob values (?, ?)',
                        ('main', pb((1, pb((1, 'file:///Users/me/My%20Code/sable'))), (2, pb((1, 1790000000))))))
            con.executemany('insert into steps values (?, ?)', [
                (0, pb((1, pb((1, 1790000100))), (12, 'e1'))), (1, pb((1, pb((1, 1790000050))), (12, 'e1'))),
                (2, pb((1, pb((1, 1790090000))), (12, 'e2')))])
            con.executemany('insert into gen_metadata values (?, ?)', [
                (0, generation(exec_id='e1')), (1, generation(exec_id='e2', name=None)), (2, generation(exec_id='e9'))])
            con.commit(), con.close()
            before = os.path.getmtime(path)
            c = ing.read_antigravity_db(path)
            self.assertEqual(os.path.getmtime(path), before)
        self.assertEqual(c['id'], 'c0ffee00-0000-0000-0000-000000000000')
        self.assertEqual(c['folder'], '/Users/me/My Code/sable')
        self.assertEqual(c['request'], 'Design review of Sable, a tattoo PWA')
        # each generation is dated by the first step of its turn, else by the conversation's start
        self.assertEqual([int(g['ts'].timestamp()) for g in c['gens']], [1790000050, 1790090000, 1790000000])


class AntigravityTasks(unittest.TestCase):
    @staticmethod
    def step(at, *cmds):
        return dict(type='PLANNER_RESPONSE', created_at=at,
                    tool_calls=[dict(name='run_command', args=dict(CommandLine='"%s"' % c)) for c in cmds])

    def test_mode_and_effort_come_from_the_model_name(self):
        self.assertEqual(ing.antigravity_model('Orchestrator (Argon)'), 'gemini-4-argon')
        self.assertEqual(ing.antigravity_model('Gemini 4 Hydrogen (Orchestrator)'), 'gemini-4-hydrogen')
        self.assertEqual([ing.antigravity_mode(n) for n in ('Orchestrator (Argon)', 'Gemini 4 Hydrogen (Orchestrator)',
                                                              'Gemini 4 Argon (High)', None)],
                         ['plan', 'execute', 'single', 'single'])
        self.assertEqual([ing.antigravity_effort(n) for n in ('Gemini 3.6 Flash (Low)', 'Orchestrator (Argon)', None)],
                         ['Low', None, None])

    def test_signals_come_from_branch_and_pr_commands(self):
        recs = [
            self.step('2026-11-10T10:00:00Z', 'git worktree add .worktrees/x -b feat/x-12 origin/main'),
            self.step('2026-11-10T11:00:00Z', 'gh pr merge 12 --squash'),
            self.step('2026-11-10T12:00:00Z', 'git checkout main && git pull', 'git push -u origin HEAD'),
            dict(type='USER_INPUT', created_at='2026-11-10T13:00:00Z', content='look at PR #99'),
            self.step('2026-11-10T14:00:00Z', 'git checkout -- src/App.jsx'),
        ]
        self.assertEqual(ing.antigravity_signals(recs), [
            (t('2026-11-10T10:00:00'), 'feat/x-12', None),
            (t('2026-11-10T11:00:00'), None, 12),
            (t('2026-11-10T12:00:00'), 'main', None),
        ])

    def test_a_call_takes_the_latest_signal_else_the_first(self):
        prs = [dict(number=12, headRefName='feat/x-12', createdAt='2026-11-10T09:00:00Z', mergedAt='2026-11-10T11:00:00Z',
                    closedAt='2026-11-10T11:00:00Z')]
        idx = ing.branch_index(prs)
        sig = [(t('2026-11-10T10:00:00'), 'feat/x-12', None), (t('2026-11-10T12:00:00'), 'main', None),
               (t('2026-11-10T13:00:00'), None, 40), (t('2026-11-10T14:00:00'), 'fix/no-pr', None)]
        task = lambda at: ing.antigravity_task(sig, t(at), idx, {12, 40})
        self.assertEqual(task('2026-11-10T09:50:00'), 'PR #12')  # before any signal: the first
        self.assertEqual(task('2026-11-10T10:30:00'), 'PR #12')
        self.assertIsNone(task('2026-11-10T12:30:00'))  # back on main
        self.assertEqual(task('2026-11-10T13:30:00'), 'PR #40')
        self.assertIsNone(task('2026-11-10T14:30:00'))  # a branch with no PR is not a task
        self.assertIsNone(ing.antigravity_task([], t('2026-11-10T10:00:00'), idx, {12}))

    def test_a_review_run_takes_the_task_of_the_claude_reply_that_launched_it(self):
        launches = [(t('2026-11-10T10:00:00'), 'PR #12'), (t('2026-11-10T10:20:00'), 'PR #13')]
        self.assertEqual(ing.launched_by(launches, t('2026-11-10T10:00:20')), 'PR #12')
        self.assertEqual(ing.launched_by(launches, t('2026-11-10T10:21:00')), 'PR #13')
        self.assertIsNone(ing.launched_by(launches, t('2026-11-10T09:00:00')))
        self.assertIsNone(ing.launched_by(launches, t('2026-11-10T11:00:00')))  # too long after


class GeminiCli(unittest.TestCase):
    def test_token_counts(self):
        u = ing.gemini_cli_usage({'input': 19243, 'output': 23, 'cached': 15071, 'thoughts': 151, 'tool': 2})
        # Gemini counts cached tokens inside input and thinking outside output
        self.assertEqual(u, dict(input=4174, cw5=0, cw1h=0, cache_read=15071, output=174, thinking=151))

    def test_each_reply_counts_once(self):
        tokens = {'input': 10, 'output': 1, 'cached': 0, 'thoughts': 0, 'tool': 0}
        records = [
            {'sessionId': 's', 'kind': 'main'},
            {'$set': {'messages': [{'id': 'a', 'type': 'gemini', 'timestamp': '2026-06-04T21:00:00Z',
                                    'model': 'gemini-3-flash-preview', 'tokens': tokens}]}},
            {'id': 'a', 'type': 'gemini', 'timestamp': '2026-06-04T21:00:00Z', 'model': 'gemini-3-flash-preview', 'tokens': tokens},
            {'id': 'b', 'type': 'user', 'timestamp': '2026-06-04T21:01:00Z', 'content': 'hi'},
            {'id': 'c', 'type': 'gemini', 'timestamp': '2026-06-04T21:02:00Z', 'model': 'gemini-3-flash-preview', 'tokens': tokens},
        ]
        replies = ing.gemini_cli_replies(records)
        self.assertEqual([r['model'] for r in replies], ['gemini-3-flash-preview'] * 2)
        self.assertEqual(replies[1]['ts'], t('2026-06-04T21:02:00'))


class Shrink(unittest.TestCase):
    def row(self, day, tool, tokens, model='m'):
        return dict(day=day, tool=tool, model=model, input=tokens, cw5=0, cw1h=0, cache_read=0, output=0, thinking=0)

    def test_growth_and_regrouping_are_fine(self):
        old = [self.row('2026-07-01', 'Codex', 100), self.row('2026-10-21', 'Claude Code', 50)]
        new = [self.row('2026-07-01', 'Codex', 60, model='a'), self.row('2026-07-01', 'Codex', 40, model='b'),
               self.row('2026-10-21', 'Claude Code', 80), self.row('2026-10-26', 'Claude Code', 5)]
        self.assertEqual(ing.shrunk_days(old, new), [])

    def test_reports_days_whose_tokens_went_down_or_vanished(self):
        old = [self.row('2026-07-01', 'Codex', 100), self.row('2026-07-02', 'Codex', 70),
               self.row('2026-07-02', 'Claude Code', 9)]
        new = [self.row('2026-07-01', 'Codex', 99), self.row('2026-07-02', 'Claude Code', 9)]
        self.assertEqual(ing.shrunk_days(old, new),
                         [('2026-07-01', 'Codex', 100, 99), ('2026-07-02', 'Codex', 70, 0)])


class RefreshStamp(unittest.TestCase):
    def test_stamps_the_run_in_utc_to_the_second(self):
        bst = timezone(timedelta(hours=1))
        self.assertEqual(ing.refresh_stamp(datetime(2026, 11, 8, 7, 43, 5, 999, tzinfo=bst)),
                         {'refreshed': '2026-11-08T06:43:05Z'})


class Projects(unittest.TestCase):
    def test_names_the_project_a_folder_belongs_to(self):
        home, repo = ing.HOME, ing.REPO
        pad = lambda folder: '/private/tmp/claude-502/' + folder.replace('/', '-') + '/0a1b/scratchpad'
        cases = {
            repo: 'Sable',
            repo + '/.worktrees/feat-e2e': 'Sable',
            home + '/.codex/worktrees/calendar-export/tattoo-app': 'Sable',
            home + '/code/tattoo-app-radar': 'Sable',
            pad(repo): 'Sable',
            home + '/code/Mistry Chronicles': 'Mistry Chronicles',
            home + '/Documents/Mistry Chronicles/notes': 'Mistry Chronicles',
            home + '/code/ai-usage/.worktrees/all-usage': 'ai-usage',
            pad(home + '/code/ai-usage'): 'ai-usage',
            pad(home + '/code/Mistry Chronicles'): 'Mistry Chronicles',
            pad(home + '/code/ai-usage/.worktrees/all-usage'): 'ai-usage',
            home + '/.claude/projects/' + (home + '/code/ai-usage').replace('/', '-') + '/s.jsonl': 'ai-usage',
            home: 'Home',
            '/opt/elsewhere': 'Other',
            None: 'Unknown',
            '': 'Unknown',
        }
        with mock.patch.object(ing, 'code_folders', lambda: ['ai', 'ai-usage', 'Mistry Chronicles', 'tattoo-app']):
            self.assertEqual({k: ing.project_of(k) for k in cases}, cases)


class CloudSessions(unittest.TestCase):
    def test_each_session_day_becomes_a_usage_row(self):
        doc = {'sessions': [{'title': 'Web work', 'project': 'Sable', 'model': 'claude-opus-5-5', 'days': [
            {'day': '2026-11-05', 'replies': 3, 'input': 10, 'cw5': 20, 'cw1h': 30, 'cache_read': 40, 'output': 50}]}]}
        self.assertEqual(ing.cloud_rows(doc), [dict(
            day='2026-11-05', model='claude-opus-5-5', project='Sable', replies=3,
            usage=dict(input=10, cw5=20, cw1h=30, cache_read=40, output=50, thinking=0))])


if __name__ == '__main__':
    unittest.main()


def day_row(day, tool='Claude Code', model='claude-opus-5-5', replies=10, cost_usd=10.0, cache_read=0,
            rebuilds=0, rebuild_tokens=0, **kw):
    row = dict(day=day, tool=tool, model=model, role='main', attributed=True, project='Sable', replies=replies,
               cost_usd=cost_usd if tool == 'Claude Code' else None, rebuilds=rebuilds,
               rebuild_tokens=rebuild_tokens, input=0, cw5=0, cw1h=0, cache_read=cache_read, output=0, thinking=0)
    row.update(kw)
    return row


def task_row(n, model='claude-opus-5-5', cost=5.0, shipped='2026-11-01', size='S', ci=True, **kw):
    row = dict(task='PR #%d' % n, title='Task %d' % n, size=size, shipped=shipped, started=shipped, cost_usd=cost,
               primary_model=model, ci_first_pass=ci, rework=0, replies=20)
    row.update(kw)
    return row


class Insights(unittest.TestCase):
    def titles(self, daily, tasks=()):
        return [i['title'] for i in ing.insights(daily, list(tasks))['items']]

    def test_no_claude_usage_means_no_insights(self):
        self.assertEqual(ing.insights([day_row('2026-11-09', tool='Codex')], []), dict(through=None, items=[]))

    def test_weeks_count_back_from_the_last_claude_day(self):
        daily = [day_row('2026-11-09', cost_usd=30), day_row('2026-11-03', cost_usd=20),
                 day_row('2026-11-02', cost_usd=10), day_row('2026-10-27', cost_usd=10),
                 day_row('2026-10-26', cost_usd=5)]
        out = ing.insights(daily, [])
        self.assertEqual(out['through'], '2026-11-09')
        spend = out['items'][0]
        self.assertEqual(spend['title'], 'Claude spend up 150% on the week before')
        self.assertIn('$50 in the last 7 days, against $20.', spend['detail'])
        self.assertIn('third week running', spend['detail'])
        self.assertIn('Busiest day: Mon 9 Nov, at $30.', spend['detail'])

    def test_spend_gives_the_two_weeks_before_for_scale(self):
        daily = [day_row('2026-11-09', cost_usd=30), day_row('2026-11-01', cost_usd=20),
                 day_row('2026-10-25', cost_usd=90), day_row('2026-10-18', cost_usd=80)]
        spend = next(i for i in ing.insights(daily, [])['items'] if i['area'] == 'spend')
        self.assertIn('$30 in the last 7 days, against $20. The two weeks before: $90 and $80.', spend['detail'])

    def test_level_spend_says_so(self):
        self.assertIn('Claude spend about level with the week before',
                      self.titles([day_row('2026-11-09', cost_usd=10), day_row('2026-11-01', cost_usd=10.5)]))

    def test_suggests_sonnet_when_opus_does_everything_and_sonnet_is_cheaper(self):
        daily = [day_row('2026-11-09')]
        tasks = [task_row(i, cost=5) for i in range(3)] + [
            task_row(10 + i, model='claude-sonnet-5-5', cost=1) for i in range(3)]
        out = ing.insights(daily, tasks)['items']
        tip = next(i for i in out if i['title'] == 'Try Sonnet for small and medium jobs')
        self.assertIn('median $5.00 on Opus and $1.00 on Sonnet', tip['detail'])
        self.assertIn('passed CI first time 100% and 100%', tip['detail'])
        # Too few Sonnet tasks to compare: no tip.
        self.assertNotIn('Try Sonnet for small and medium jobs', self.titles(daily, tasks[:5]))
        # Sonnet already does a fair share: no tip.
        mixed = daily + [day_row('2026-11-08', model='claude-sonnet-5-5', cost_usd=10)]
        self.assertNotIn('Try Sonnet for small and medium jobs', self.titles(mixed, tasks))

    def test_flags_long_context_and_prices_the_rereading(self):
        daily = [day_row('2026-11-09', replies=10, cost_usd=1.0, cache_read=2_000_000),
                 day_row('2026-11-01', replies=10, cost_usd=1.0, cache_read=1_000_000)]
        tip = next(i for i in ing.insights(daily, [])['items'] if i['area'] == 'context')
        self.assertEqual(tip['title'], 'Keep sessions to one task each')
        # 200k per reply this week, 100k last; 2M cache reads at $0.20/M = $0.40 of $1.00.
        self.assertIn('Each main-session reply read 200k tokens on average in the last 7 days (100k the week before)', tip['detail'])
        self.assertIn('Re-reading it was 40% of Claude spend', tip['detail'])

    def test_context_tip_leaves_subagents_out(self):
        daily = [day_row('2026-11-09', replies=10, cost_usd=1.0, cache_read=2_000_000),
                 day_row('2026-11-09', role='subagent', replies=10, cost_usd=1.0, cache_read=9_000_000),
                 day_row('2026-11-01', replies=10, cost_usd=1.0, cache_read=1_900_000)]
        tip = next(i for i in ing.insights(daily, [])['items'] if i['area'] == 'context')
        self.assertIn('Each main-session reply read 200k tokens on average in the last 7 days (190k the week before)',
                      tip['detail'])
        # Main sessions' $0.40 of re-reading out of the week's $2.00.
        self.assertIn('Re-reading it was 20% of Claude spend', tip['detail'])

    def test_heavy_subagents_name_the_task_behind_them(self):
        daily = [day_row('2026-11-09', cache_read=100_000),
                 day_row('2026-11-09', role='subagent', replies=100, cost_usd=1.0, cache_read=22_000_000),
                 day_row('2026-11-01', role='subagent', replies=50, cost_usd=1.0, cache_read=6_000_000)]
        tasks = [task_row(7, shipped='2026-11-08', subagent_replies=80),
                 task_row(8, shipped='2026-11-08', subagent_replies=20)]
        tip = next(i for i in ing.insights(daily, tasks)['items'] if i['area'] == 'subagents')
        self.assertEqual(tip['kind'], 'tip')
        self.assertIn('Each subagent reply read 220k tokens on average in the last 7 days (120k the week before)',
                      tip['detail'])
        self.assertIn('PR #7 made 80 of the 100.', tip['detail'])
        # No single task behind most of it: no name.
        even = [task_row(n, shipped='2026-11-08', subagent_replies=33) for n in (1, 2, 3)]
        tip = next(i for i in ing.insights(daily, even)['items'] if i['area'] == 'subagents')
        self.assertNotIn('PR #', tip['detail'])
        # Not up on the week before, or only a handful of replies: no tip.
        level = daily[:2] + [day_row('2026-11-01', role='subagent', replies=50, cost_usd=1.0, cache_read=11_000_000)]
        self.assertNotIn('subagents', [i['area'] for i in ing.insights(level, tasks)['items']])
        few = daily[:1] + [day_row('2026-11-09', role='subagent', replies=10, cost_usd=1.0, cache_read=9_000_000)]
        self.assertNotIn('subagents', [i['area'] for i in ing.insights(few, tasks)['items']])

    def test_praises_a_clear_drop_in_context(self):
        daily = [day_row('2026-11-09', cache_read=1_000_000), day_row('2026-11-01', cache_read=1_400_000)]
        self.assertIn('Leaner sessions this week', self.titles(daily))

    def test_prices_cache_rebuilds_at_the_one_hour_write_rate(self):
        daily = [day_row('2026-11-09', rebuilds=3, rebuild_tokens=200_000)]
        tip = next(i for i in ing.insights(daily, [])['items'] if i['area'] == 'rebuilds')
        # 200k tokens at Opus 5.5's $4 input x 2 for a 1-hour write = $1.60.
        self.assertIn('3 cache rebuilds cost $1.60 in the last 7 days (0 the week before)', tip['detail'])
        self.assertNotIn('Start fresh after a break instead of resuming',
                         self.titles([day_row('2026-11-09', rebuilds=2, rebuild_tokens=500_000)]))

    def test_compares_recent_ci_first_passes_with_earlier_ones(self):
        daily = [day_row('2026-11-09')]
        earlier = [task_row(i, shipped='2026-10-01') for i in range(4)]
        worse = [task_row(10 + i, shipped='2026-11-05', ci=i > 1) for i in range(4)]
        tip = next(i for i in ing.insights(daily, earlier + worse)['items'] if i['area'] == 'ci')
        self.assertIn('2 of 4 tasks shipped in the last 14 days passed CI first time, against 100% before '
                      '(missed: PR #10, PR #11)', tip['detail'])
        better = [task_row(i, shipped='2026-10-01', ci=i > 1) for i in range(4)] + [
            task_row(10 + i, shipped='2026-11-05') for i in range(4)]
        self.assertIn('CI passing first time more often', self.titles(daily, better))

    def test_rework_tip_judges_only_tasks_that_have_had_their_14_days(self):
        # Last Claude day 9 Nov: a task shipped after 26 Oct could still be fixed, so it says nothing yet.
        tasks = [task_row(1, shipped='2026-10-20', rework=4), task_row(2, shipped='2026-10-26', rework=1),
                 task_row(3, shipped='2026-09-01', rework=9), task_row(4, shipped='2026-10-22', rework=0),
                 task_row(5, shipped='2026-10-22', rework=None), task_row(6, shipped='2026-11-02', rework=7),
                 task_row(7, shipped='2026-11-02', rework=0)]
        tip = next(i for i in ing.insights([day_row('2026-11-09')], tasks)['items'] if i['area'] == 'rework')
        # Counts tasks: one fix can touch several tasks' files, so adding the commits up would count it twice.
        self.assertIn('2 of 3 tasks shipped two to six weeks ago had a fix touch the same files within 14 days, '
                      'most PR #1 (4)', tip['detail'])

    def test_notes_big_swings_between_tools(self):
        daily = [day_row('2026-11-09'), day_row('2026-11-08', tool='Antigravity', model='gemini-4-argon', replies=240),
                 day_row('2026-11-01', tool='Antigravity', model='gemini-4-argon', replies=100)]
        self.assertIn('Antigravity use up 2.4x', self.titles(daily))
        quiet = daily[:1] + [day_row('2026-11-08', tool='Codex', model='gpt-6-sol', replies=40),
                             day_row('2026-11-01', tool='Codex', model='gpt-6-sol', replies=10)]
        self.assertFalse([t for t in self.titles(quiet) if t.startswith('Codex')])

    def test_names_a_task_far_above_the_median(self):
        tasks = [task_row(i, cost=2, shipped='2026-10-01') for i in range(3)] + [
            task_row(9, cost=10, shipped='2026-11-08', title='Guest spots')]
        trend = next(i for i in ing.insights([day_row('2026-11-09')], tasks)['items'] if i['area'] == 'tasks')
        self.assertEqual(trend['title'], 'Biggest task this week: PR #9')
        self.assertIn('"Guest spots" cost $10, about 5 times your median task ($2.00)', trend['detail'])

    def test_a_task_costs_what_every_ai_spent_on_it(self):
        tasks = [task_row(i, cost=1, codex_cost_usd=1.0, shipped='2026-10-01') for i in range(3)] + [
            task_row(8, cost=5, shipped='2026-11-08'),
            task_row(9, cost=0, gemini_cost_usd=12.0, shipped='2026-11-08', title='Show pack')]
        trend = next(i for i in ing.insights([day_row('2026-11-09')], tasks)['items'] if i['area'] == 'tasks')
        self.assertEqual(trend['title'], 'Biggest task this week: PR #9')
        self.assertIn('"Show pack" cost $12, about 6 times your median task ($2.00)', trend['detail'])

    def test_tips_come_before_trends_and_the_list_is_capped(self):
        items = ing.insights([day_row('2026-11-09', rebuilds=5, rebuild_tokens=1_000_000, cache_read=5_000_000),
                              day_row('2026-11-01')], [])['items']
        kinds = [i['kind'] for i in items]
        self.assertEqual(kinds, sorted(kinds))  # every 'tip' before any 'trend'
        self.assertEqual(kinds[0], 'tip')
        self.assertLessEqual(len(items), 8)


class WaveformProjects(unittest.TestCase):
    def test_each_row_ends_with_its_project_index_first_seen_order(self):
        u = dict(input=1, cw5=0, cw1h=0, cache_read=0, output=1, thinking=0)
        replies = [
            dict(ts=t('2026-10-02T10:00:00'), model='m', usage=u, sidechain=False, project='Sable'),
            dict(ts=t('2026-10-02T14:00:00'), model='m', usage=u, sidechain=False),  # no project
        ]
        codex = [dict(ts=t('2026-10-02T11:00:00'), model='m', usage=u, role='main', project='ai-usage')]
        agy = [
            dict(ts=t('2026-10-02T12:00:00'), tool='Antigravity', model='m', role='agent', usage=u, project='Sable'),
            dict(ts=t('2026-10-02T13:00:00'), tool='Antigravity', model='m', role='agent', usage=u, project=None),
        ]
        w = ing.build_waveform(replies, codex, since=t('2026-09-21T00:00:00'), agy_rows=agy)
        self.assertEqual(w['fields'][-2], 'project')
        self.assertEqual(w['projects'], ['Sable', 'ai-usage', 'Unknown'])
        # time order: Claude Sable, Codex ai-usage, Antigravity Sable, Antigravity none, Claude none
        self.assertEqual([r[2] for r in w['rows']], [0, 1, 2, 2, 0])
        self.assertEqual([r[-2] for r in w['rows']], [0, 1, 0, 2, 2])
        self.assertTrue(all(len(r) == len(w['fields']) for r in w['rows']))


class WaveformSessions(unittest.TestCase):
    U = dict(input=1, cw5=0, cw1h=0, cache_read=0, output=1, thinking=0)

    def build(self):
        u = self.U
        replies = [
            dict(ts=t('2026-10-02T10:00:00'), model='m', usage=u, sidechain=False, session='s1'),
            dict(ts=t('2026-10-02T14:00:00'), model='m', usage=u, sidechain=False),  # no session
        ]
        codex = [dict(ts=t('2026-10-02T11:00:00'), model='m', usage=u, role='main', session='s1')]
        agy = [
            dict(ts=t('2026-10-02T12:00:00'), tool='Antigravity', model='m', role='agent', usage=u, session='s2'),
            dict(ts=t('2026-10-02T13:00:00'), tool='Antigravity', model='m', role='agent', usage=u, session='s2'),
        ]
        return ing.build_waveform(replies, codex, since=t('2026-09-21T00:00:00'), agy_rows=agy)

    def test_sessions_are_listed_first_seen_and_keyed_by_tool_and_id(self):
        w = self.build()
        # time order: Claude s1, Codex s1, Antigravity s2, Antigravity s2, Claude none
        self.assertEqual([r[2] for r in w['rows']], [0, 1, 2, 2, 0])
        self.assertEqual(w['sessions'], ['s1', 's1', 's2'])  # same id from two tools: two entries
        self.assertEqual([r[-1] for r in w['rows']], [0, 1, 2, 2, -1])

    def test_missing_session_is_minus_one_and_adds_nothing(self):
        w = self.build()
        self.assertEqual(w['rows'][-1][-1], -1)
        self.assertEqual(len(w['sessions']), 3)

    def test_fields_end_with_session_and_rows_match(self):
        w = self.build()
        self.assertEqual(w['fields'][-1], 'session')
        self.assertTrue(all(len(r) == len(w['fields']) for r in w['rows']))


class WaveformMerges(unittest.TestCase):
    def merges(self, commits):
        return ing.build_waveform([], [], since=t('2026-10-01T00:00:00'), main_commits=commits)['merges']

    def commit(self, short, at, subject):
        return dict(sha=short * 5, short=short, at=t(at), subject=subject, files=[], lines=0)

    def test_filters_by_since_sorts_oldest_first_and_carries_fields(self):
        m = self.merges([
            self.commit('bbb', '2026-10-05T00:00:00', 'feat(x): later (#200)'),
            self.commit('old', '2026-09-01T00:00:00', 'feat(x): too old (#1)'),
            self.commit('aaa', '2026-10-03T00:00:00', 'fix(y): earlier (#150)'),
        ])
        self.assertEqual(m, [
            [int(t('2026-10-03T00:00:00').timestamp()), 'aaa', 'fix(y): earlier (#150)', 150],
            [int(t('2026-10-05T00:00:00').timestamp()), 'bbb', 'feat(x): later (#200)', 200],
        ])

    def test_pr_number_is_the_last_trailing_one_or_none(self):
        m = self.merges([
            self.commit('a', '2026-10-02T00:00:00', 'feat(x): thing (#183) (#200)'),
            self.commit('b', '2026-10-03T00:00:00', 'chore: direct push'),
        ])
        self.assertEqual([x[3] for x in m], [200, None])

    def test_no_commits_gives_empty_list(self):
        self.assertEqual(ing.build_waveform([], [], since=t('2026-10-01T00:00:00'))['merges'], [])


class EstimatedCosts(unittest.TestCase):
    U = dict(input=1_000_000, cw5=0, cw1h=0, cache_read=10_000_000, output=100_000, thinking=50_000)

    def test_named_gpt_model(self):
        # GPT-6.2 Sol: $2 input, $0.10 cached, $10 output per million
        self.assertAlmostEqual(ing.est_cost('gpt-6.2-sol', self.U), 2 + 1 + 1)

    def test_any_flash_model_uses_the_flash_rate(self):
        self.assertEqual(ing.est_price('gemini-3.8-flash-tiered'), ing.EST_PRICES['gemini-flash'])

    def test_unnamed_model_takes_the_fallback(self):
        self.assertIsNone(ing.est_cost('codex-auto-review', self.U))
        self.assertAlmostEqual(ing.est_cost('codex-auto-review', self.U, 'gpt-6.2-sol'), 4)

    def test_claude_elsewhere_is_priced_at_list(self):
        self.assertAlmostEqual(ing.est_cost('claude-opus-5-5', self.U), ing.cost('claude-opus-5-5', self.U))

    def test_argon_doubled_on_1_december(self):
        # $2 input, $0.10 cached, $10 output to 30 November; $4, $0.20, $20 from 1 December
        self.assertAlmostEqual(ing.est_cost('gemini-4-argon', self.U, day='2026-11-30'), 2 + 1 + 1)
        self.assertAlmostEqual(ing.est_cost('gemini-4-argon', self.U, day='2026-12-01'), 4 + 2 + 2)

    def test_without_a_day_the_current_rate_applies(self):
        self.assertAlmostEqual(ing.est_cost('gemini-4-argon', self.U), 4 + 2 + 2)

    def test_price_list_shows_both_argon_rates(self):
        argon = [(r['input'], r['output'], r['cache_read'], r.get('since'), r.get('until'))
                 for r in ing.est_price_rows() if r['model'] == 'gemini-4-argon']
        self.assertEqual(argon, [(4.0, 20.0, 0.20, '2026-12-01', None), (2.0, 10.0, 0.10, None, '2026-11-30')])
        self.assertTrue(all(r['estimated'] for r in ing.est_price_rows()))


class Unpriced(unittest.TestCase):
    def test_names_claude_models_with_usage_and_no_price(self):
        rows = [day_row('2026-12-21', model='claude-opus-9'), day_row('2026-12-22', model='claude-opus-9'),
                day_row('2026-12-22', model='claude-haiku-9'), day_row('2026-12-22', model='claude-opus-5-6')]
        self.assertEqual(ing.unpriced(rows), ['claude-haiku-9', 'claude-opus-9'])

    def test_leaves_out_other_makers_and_odd_names(self):
        rows = [day_row('2026-12-22', tool='Codex', model='gpt-9', cost_usd=None), day_row('2026-12-22', model='unknown'),
                day_row('2026-12-22', model='claude-x" & (do shell script "id")')]
        self.assertEqual(ing.unpriced(rows), [])


def oc_data(model='deepseek-v4.1-flash-free', provider='opencode', cost=0, tokens=None, at=1796248968256):
    return dict(time=dict(created=at), model=dict(id=model, providerID=provider), cost=cost, tokens=tokens or dict(
        input=125, output=623, reasoning=1451, cache=dict(read=12544, write=10)))


class Opencode(unittest.TestCase):
    def call(self, parent=None, **kw):
        return ing.opencode_call('m1', 's1', parent, ing.HOME + '/code/opencode-play', oc_data(**kw))

    def test_model_names_from_gateways_match_the_ledgers(self):
        for raw, name in {
                'anthropic/claude-opus-5.6': 'claude-opus-5-6', '~anthropic/claude-opus-5.6[1m]': 'claude-opus-5-6',
                'global.anthropic.claude-fable-5-2': 'claude-fable-5-2', 'openai/gpt-6.2-sol': 'gpt-6.2-sol',
                'recursive/flint-v1.0:free': 'flint-v1.0-free', 'gemini-3.8-flash': 'gemini-3.8-flash'}.items():
            self.assertEqual(ing.norm_model(raw), name)

    def test_counts_cache_and_thinking_like_the_other_tools(self):
        c = self.call()
        self.assertEqual(c['usage'], dict(input=125, cw5=10, cw1h=0, cache_read=12544, output=2074, thinking=1451))
        self.assertEqual((c['project'], c['role'], c['provider']), ('opencode-play', 'agent', 'opencode'))
        self.assertEqual(self.call(parent='s0')['role'], 'subagent')

    def test_a_failed_call_is_left_out(self):
        self.assertIsNone(self.call(tokens=dict(input=0, output=0)))
        self.assertIsNone(ing.opencode_call('m', 's', None, '/x', dict(time=dict(created=1), model=dict(id='x'))))

    def test_free_is_told_apart_from_no_price(self):
        self.assertEqual(self.call()['cost'], 0)
        self.assertEqual(self.call(model='deepseek/deepseek-v4', provider='openrouter', cost=0.02)['cost'], 0.02)
        self.assertIsNone(self.call(model='deepseek/deepseek-v4', provider='openrouter')['cost'])

    def test_unpriced_names_opencode_models_that_are_not_free(self):
        rows = [day_row('2026-12-29', tool='opencode', model='deepseek-v4', unpriced=2),
                day_row('2026-12-29', tool='opencode', model='flint-v1.0-free')]
        self.assertEqual(ing.unpriced(rows), ['deepseek-v4'])

    def make_db(self, folder, ids):
        con = sqlite3.connect(os.path.join(folder, 'opencode.db'))
        con.executescript('drop table if exists session_v2; drop table if exists session_message;'
                          'create table session_v2 (id text, parent_id text, directory text);'
                          'create table session_message (id text, session_id text, type text, data text);')
        con.execute('insert into session_v2 values (?, ?, ?)', ('s1', None, ing.HOME + '/code/opencode-play'))
        con.executemany('insert into session_message values (?, ?, ?, ?)',
                        [(i, 's1', 'assistant', json.dumps(oc_data())) for i in ids] + [('u', 's1', 'user', '{}')])
        con.commit()
        con.close()

    def test_keeps_calls_whose_session_was_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_db(d, ['a', 'b'])
            rows, saved = ing.load_opencode([], d)
            self.assertEqual([r['id'] for r in rows], ['a', 'b'])
            self.make_db(d, ['b', 'c'])
            rows, saved = ing.load_opencode(json.loads(json.dumps(saved)), d)
            self.assertEqual([c['id'] for c in saved], ['a', 'b', 'c'])
            self.assertEqual((rows[0]['tool'], rows[0]['ts'].year), ('opencode', 2026))

    def test_a_database_it_cannot_read_does_not_stop_the_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_db(d, ['a'])
            _, saved = ing.load_opencode([], d)
            con = sqlite3.connect(os.path.join(d, 'opencode.db'))
            con.execute('drop table session_message')
            con.commit()
            con.close()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rows, _ = ing.load_opencode(saved, d)
            self.assertEqual([r['id'] for r in rows], ['a'])
            self.assertIn('could not read opencode.db', out.getvalue())

    def test_waveform_gives_opencode_its_own_tool_code(self):
        t = datetime(2026, 12, 2, tzinfo=timezone.utc)
        row = dict(self.call(), ts=t, task=None)
        self.assertEqual(ing.build_waveform([], [], t, opencode_rows=[row])['rows'][0][2], 3)
