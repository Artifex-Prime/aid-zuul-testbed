"""zuul-web's redelivery of the GitHub App's failed deliveries (deploy/zuul/server/web/redeliver.py, #2946)."""
from datetime import datetime, timezone
import importlib.util
import logging
from pathlib import Path
import sys
import types
import unittest
import unittest.mock

root = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('redeliver', root / 'deploy/zuul/server/web/redeliver.py')
redeliver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(redeliver)

NOW = datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc).timestamp()
HEAD, OLD = 'a' * 40, 'b' * 40


def at(minutes_ago):
    return datetime.fromtimestamp(NOW - minutes_ago * 60, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def attempt(id, guid, minutes_ago, status, event='issue_comment', action='created', redelivery=False):
    return {'id': id, 'guid': guid, 'delivered_at': at(minutes_ago), 'redelivery': redelivery, 'status_code': status,
            'event': event, 'action': action, 'installation_id': 7}


class FakeGitHub:
    """The App's deliveries, their payloads and the repository's current state."""

    def __init__(self, attempts, payloads, pulls=None, branches=None):
        self.attempts, self.payloads = attempts, payloads
        self.pulls, self.branches = pulls or {}, branches or {}
        self.sent, self.since, self.short = [], None, None

    def deliveries(self, since):
        self.since = since
        return sorted(self.attempts, key=lambda a: a['delivered_at'], reverse=True), self.short

    def delivery(self, delivery_id):
        guid = next(a['guid'] for a in self.attempts if a['id'] == delivery_id)
        payload = self.payloads[guid]
        if isinstance(payload, Exception):
            raise payload
        return {'id': delivery_id, 'request': {'payload': payload}}

    def redeliver(self, delivery_id):
        self.sent.append(delivery_id)

    def pull(self, installation, repo, number):
        assert installation == 7
        return self.pulls[(repo, number)]

    def branch_head(self, installation, repo, branch):
        assert installation == 7
        return self.branches.get((repo, branch))


REPO = {'full_name': 'kristofk/psionic', 'default_branch': 'main'}
OPEN = {'state': 'open', 'merged': False, 'head': {'sha': HEAD}}


def comment(number=78):
    return {'action': 'created', 'repository': REPO, 'issue': {'number': number, 'pull_request': {'url': 'x'}},
            'comment': {'body': 'regate'}}


class Look(unittest.TestCase):
    def look(self, github, looks=1):
        redeliverer = redeliver.Redeliverer(github, clock=lambda: NOW)
        with self.assertLogs('zuul.aid.Redeliver', 'INFO') as logs:
            logging.getLogger('zuul.aid.Redeliver').info('start')
            for _ in range(looks):
                redeliverer.look()
        return logs.output

    def test_a_failed_comment_on_an_open_pull_request_is_redelivered_once_it_waited(self):
        github = FakeGitHub([attempt(1, 'g1', 10, 502), attempt(2, 'g2', 2, 502), attempt(3, 'g3', 30, 0)],
                            {'g1': comment(), 'g2': comment(), 'g3': comment()},
                            pulls={('kristofk/psionic', 78): OPEN})
        logs = self.look(github)
        # The oldest first; g2 failed two minutes ago, inside the first five minutes' wait. A timeout (0) failed too.
        self.assertEqual(github.sent, [3, 1])
        self.assertEqual(github.since, NOW - 6 * 3600)
        self.assertTrue(any('Redelivered g1 (issue_comment.created' in line and 'redelivery 1 of 4' in line
                            for line in logs), logs)

    def test_an_answer_below_500_ends_a_delivery(self):
        github = FakeGitHub([attempt(1, 'ok', 20, 200), attempt(2, 'refused', 20, 401),
                             attempt(3, 'later', 30, 502), attempt(4, 'later', 20, 202, redelivery=True)],
                            {}, pulls={('kristofk/psionic', 78): OPEN})
        self.look(github)
        self.assertEqual(github.sent, [])

    def test_each_redelivery_waits_twice_as_long_and_four_are_the_most(self):
        attempts = [attempt(1, 'twice', 60, 502), attempt(2, 'twice', 50, 502, redelivery=True),
                    attempt(3, 'twice', 9, 502, redelivery=True),  # third waits 20 minutes after the second
                    attempt(4, 'once', 60, 502), attempt(5, 'once', 11, 502, redelivery=True),  # 10 after the first
                    attempt(9, 'done', 200, 502)]
        attempts += [attempt(10 + i, 'done', 150 - 30 * i, 502, redelivery=True) for i in range(4)]
        github = FakeGitHub(attempts, {g: comment() for g in ('twice', 'once', 'done')},
                            pulls={('kristofk/psionic', 78): OPEN})
        logs = self.look(github, looks=2)
        self.assertEqual(github.sent, [5, 5])
        warnings = [line for line in logs if line.startswith('WARNING') and 'done' in line]
        self.assertEqual(len(warnings), 1, logs)  # said once, not at every look
        self.assertIn('still failing after 4 redeliveries', warnings[0])

    def test_a_delivery_whose_original_is_outside_the_window_is_left(self):
        github = FakeGitHub([attempt(1, 'old', 30, 502, redelivery=True)], {'old': comment()},
                            pulls={('kristofk/psionic', 78): OPEN})
        self.look(github)
        self.assertEqual(github.sent, [])
        github = FakeGitHub([attempt(1, 'old', 6 * 60 + 1, 502)], {'old': comment()},
                            pulls={('kristofk/psionic', 78): OPEN})
        self.look(github)
        self.assertEqual(github.sent, [])

    def test_at_most_thirty_a_look(self):
        attempts = [attempt(i, f'g{i}', 100 - i, 502) for i in range(40)]
        github = FakeGitHub(attempts, {f'g{i}': comment() for i in range(40)}, pulls={('kristofk/psionic', 78): OPEN})
        self.look(github)
        self.assertEqual(github.sent, list(range(30)))

    def test_a_short_read_is_told_once(self):
        github = FakeGitHub([attempt(1, 'g', 10, 502)], {'g': comment()}, pulls={('kristofk/psionic', 78): OPEN})
        github.short = at(200)
        logs = self.look(github, looks=2)
        self.assertEqual(github.sent[0], 1)  # what was read is still redelivered
        short = [line for line in logs if 'read back to' in line]
        self.assertEqual(len(short), 1, logs)
        self.assertIn(f'read back to {at(200)} only, not to {at(360)}: 1000 pages', short[0])

    def test_what_github_cannot_say_is_current_waits_for_the_next_look(self):
        github = FakeGitHub([attempt(1, 'g', 10, 502)], {'g': OSError('down')}, pulls={('kristofk/psionic', 78): OPEN})
        logs = self.look(github, looks=2)
        self.assertEqual(github.sent, [])
        self.assertEqual(len([line for line in logs if 'Cannot tell whether g ' in line]), 1, logs)


    def test_a_superseded_delivery_is_asked_about_once(self):
        github = FakeGitHub([attempt(1, 'g', 10, 502)], {'g': comment()},
                            pulls={('kristofk/psionic', 78): {'state': 'closed', 'merged': True, 'head': {'sha': HEAD}}})
        asked = []
        delivery = github.delivery
        github.delivery = lambda delivery_id: asked.append(delivery_id) or delivery(delivery_id)
        logs = self.look(github, looks=3)
        self.assertEqual((github.sent, asked), ([], [1]))
        self.assertEqual(len([line for line in logs if 'superseded, kristofk/psionic#78 is merged' in line]), 1, logs)


class Superseded(unittest.TestCase):
    def reason(self, event, payload, pulls=None, branches=None):
        github = FakeGitHub([], {}, pulls=pulls, branches=branches)
        return redeliver.superseded(github, 7, event, payload)

    def pr_event(self, action, head=HEAD, number=84):
        return {'action': action, 'repository': REPO, 'pull_request': {'number': number, 'head': {'sha': head}}}

    def test_pull_request_events(self):
        pulls = {('kristofk/psionic', 84): OPEN}
        self.assertIsNone(self.reason('pull_request', self.pr_event('opened'), pulls))
        self.assertIsNone(self.reason('pull_request_review', self.pr_event('submitted'), pulls))
        # #84's opened for a head a push had already replaced: a check on an old head.
        self.assertIn('is at aaaaaaaaaaaa, not bbbbbbbbbbbb',
                      self.reason('pull_request', self.pr_event('opened', OLD), pulls))
        self.assertIn('not bbbb', self.reason('pull_request', self.pr_event('synchronize', OLD), pulls))
        merged = {('kristofk/psionic', 84): {'state': 'closed', 'merged': True, 'head': {'sha': HEAD}}}
        self.assertEqual(self.reason('pull_request_review', self.pr_event('submitted'), merged),
                         'kristofk/psionic#84 is merged')
        self.assertEqual(self.reason('pull_request', self.pr_event('ready_for_review'), merged),
                         'kristofk/psionic#84 is merged')

    def test_a_close_still_counts_while_the_pull_request_is_closed(self):
        closed = {('kristofk/psionic', 84): {'state': 'closed', 'merged': False, 'head': {'sha': HEAD}}}
        self.assertIsNone(self.reason('pull_request', self.pr_event('closed', OLD), closed))
        self.assertEqual(self.reason('pull_request', self.pr_event('closed'), {('kristofk/psionic', 84): OPEN}),
                         'kristofk/psionic#84 is open again')

    def test_comments(self):
        self.assertIsNone(self.reason('issue_comment', comment(), {('kristofk/psionic', 78): OPEN}))
        closed = {('kristofk/psionic', 78): {'state': 'closed', 'merged': True, 'head': {'sha': HEAD}}}
        self.assertEqual(self.reason('issue_comment', comment(), closed), 'kristofk/psionic#78 is merged')
        issue = {'action': 'created', 'repository': REPO, 'issue': {'number': 5}}
        self.assertIsNone(self.reason('issue_comment', issue))

    def test_pushes(self):
        push = {'ref': 'refs/heads/main', 'after': HEAD, 'repository': REPO}
        self.assertIsNone(self.reason('push', push, branches={('kristofk/psionic', 'main'): HEAD}))
        # post is supercedent: a newer push runs main as it is.
        self.assertIn('refs/heads/main is at bbbbbbbbbbbb',
                      self.reason('push', push, branches={('kristofk/psionic', 'main'): OLD}))
        branch = dict(push, ref='refs/heads/artifex-issue-75')
        self.assertIn('is gone', self.reason('push', branch))
        self.assertIsNone(self.reason('push', dict(branch, deleted=True)))
        self.assertIsNone(self.reason('push', dict(push, ref='refs/tags/v1')))

    def test_checks(self):
        suite = {'action': 'requested', 'repository': REPO,
                 'check_suite': {'head_branch': 'artifex-issue-75', 'head_sha': HEAD}}
        self.assertIsNone(self.reason('check_suite', suite, branches={('kristofk/psionic', 'artifex-issue-75'): HEAD}))
        self.assertIn('not aaaa', self.reason('check_suite', suite, branches={('kristofk/psionic', 'artifex-issue-75'): OLD}))
        # A real check run: head_sha on the run, its branch only on its suite (check-run-with-simple-check-suite).
        run = {'action': 'rerequested', 'repository': REPO,
               'check_run': {'head_sha': OLD, 'check_suite': {'head_branch': 'main', 'head_sha': OLD}}}
        self.assertEqual(self.reason('check_run', run, branches={('kristofk/psionic', 'main'): HEAD}),
                         'kristofk/psionic main is at aaaaaaaaaaaa, not bbbbbbbbbbbb')
        self.assertIsNone(self.reason('check_run', run, branches={('kristofk/psionic', 'main'): OLD}))
        gone = {'action': 'rerequested', 'repository': REPO,
                'check_run': {'head_sha': HEAD, 'check_suite': {'head_branch': 'x', 'head_sha': HEAD}}}
        self.assertIn('x is gone', self.reason('check_run', gone))
        # A fork's suite has no head_branch here: nothing to compare, so it goes.
        fork = {'action': 'rerequested', 'repository': REPO,
                'check_run': {'head_sha': HEAD, 'check_suite': {'head_branch': None, 'head_sha': HEAD}}}
        self.assertIsNone(self.reason('check_run', fork))

    def test_other_events_are_redelivered(self):
        self.assertIsNone(self.reason('create', {'repository': REPO, 'ref': 'x'}))
        self.assertIsNone(self.reason('installation', {}))


class Cli(unittest.TestCase):
    def github(self):
        return FakeGitHub([attempt(1, 'old', 30, 502), attempt(2, 'old', 20, 502, redelivery=True),
                           attempt(3, 'merged', 25, 502, 'pull_request_review', 'submitted'),
                           attempt(4, 'taken', 10, 200), attempt(5, 'early', 70 * 60, 502)],
                          {'old': comment(), 'merged': {'action': 'submitted', 'repository': REPO,
                                     'pull_request': {'number': 73, 'head': {'sha': HEAD}}},
                           'early': comment()},
                          pulls={('kristofk/psionic', 78): OPEN,
                                 ('kristofk/psionic', 73): {'state': 'closed', 'merged': True}})

    def run_cli(self, *args, github=None):
        import io
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch('sys.stderr', err):
            code = redeliver.main(['redeliver.py', *args], github=github or self.github(), clock=lambda: NOW, out=out)
        return code, out.getvalue(), err.getvalue()

    def test_failed_lists_each_failed_delivery_and_whether_it_still_matters(self):
        github = self.github()
        code, out, _ = self.run_cli('failed', github=github)
        self.assertEqual(code, 0)
        self.assertEqual(github.since, NOW - 6 * 3600)
        self.assertEqual(out.splitlines(), [
            'guid\tfirst attempt\tevent\tattempts\tlast status\tstate',
            f'old\t{at(30)}\tissue_comment.created\t2\t502\tcurrent',
            f'merged\t{at(25)}\tpull_request_review.submitted\t1\t502\tsuperseded: kristofk/psionic#73 is merged'])
        self.assertEqual(github.sent, [])
        code, out, _ = self.run_cli('failed', '100', github=github)
        self.assertEqual(github.since, NOW - 72 * 3600)
        self.assertIn('early\t', out)

    def test_an_incomplete_inventory_says_so_and_fails(self):
        github = self.github()
        github.short = at(40)
        code, out, err = self.run_cli('failed', github=github)
        self.assertEqual(code, 3)
        self.assertIn('old\t', out)
        self.assertIn(f'Incomplete: the App\'s deliveries were read back to {at(40)} only, 1000 pages', err)
        code, _, err = self.run_cli('redeliver', 'missing', github=github)
        self.assertEqual(code, 1)
        self.assertIn('Incomplete', err)

    def test_redeliver_one_by_its_guid(self):
        github = self.github()
        self.assertEqual(self.run_cli('redeliver', 'old', github=github)[0], 0)
        self.assertEqual(github.sent, [2])
        code, _, err = self.run_cli('redeliver', 'taken', github=github)
        self.assertEqual((code, github.sent), (1, [2]))
        self.assertIn('no failed delivery of that guid', err)
        self.assertEqual(self.run_cli('redeliver')[0], 2)
        self.assertEqual(self.run_cli('list')[0], 2)


class Response:
    def __init__(self, status=200, body=None, next_url=None):
        self.status_code, self.body = status, body
        self.content = b'' if body is None else b'x'
        self.links = {'next': {'url': next_url}} if next_url else {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise OSError(self.status_code)


class Session:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def request(self, method, url, headers, timeout):
        self.calls.append((method, url, headers['Authorization']))
        return self.answers.pop(0)

    def get(self, url, headers=None, timeout=None):
        return self.request('GET', url, headers or {'Authorization': ''}, timeout)


class Api(unittest.TestCase):
    def setUp(self):
        signed = []
        sys.modules['jwt'] = types.SimpleNamespace(
            encode=lambda claims, key, algorithm: signed.append((claims, key, algorithm)) or 'signed')
        self.signed = signed

    def tearDown(self):
        del sys.modules['jwt']

    def test_the_app_signs_with_its_key(self):
        session = Session([Response(202)])
        redeliver.GitHub(5746770, 'PEM', session, clock=lambda: NOW).redeliver(42)
        self.assertEqual(session.calls, [('POST', 'https://api.github.com/app/hook/deliveries/42/attempts',
                                          'Bearer signed')])
        self.assertEqual(self.signed, [({'iat': int(NOW) - 60, 'exp': int(NOW) + 540, 'iss': '5746770'}, 'PEM',
                                        'RS256')])

    def test_deliveries_are_read_back_to_the_window(self):
        page = lambda minutes: [attempt(minutes, f'g{minutes}', minutes, 502)]
        session = Session([Response(body=page(10), next_url='https://api.github.com/app/hook/deliveries?cursor=2'),
                           Response(body=page(400), next_url='https://api.github.com/app/hook/deliveries?cursor=3'),
                           Response(body=page(500))])
        found, short = redeliver.GitHub(1, 'PEM', session, clock=lambda: NOW).deliveries(NOW - 6 * 3600)
        self.assertEqual(([a['id'] for a in found], short), ([10, 400], None))
        self.assertEqual([c[1] for c in session.calls], ['https://api.github.com/app/hook/deliveries?per_page=100',
                                                         'https://api.github.com/app/hook/deliveries?cursor=2'])

    def test_a_failure_behind_thousands_of_newer_deliveries_is_found(self):
        # 3,000 taken deliveries in the last hour (and more arriving: the cursor does not shift), then a failed regate
        # on page 31, three hours ago.
        def taken(i):
            return attempt(1000 + i, f't{i}', 60 * i / 3000, 200)
        pages = [[taken(i) for i in range(p * 100, p * 100 + 100)] for p in range(30)]
        pages.append([attempt(1, 'regate', 180, 502), attempt(2, 'older', 7 * 60, 200)])
        url = lambda p: f'https://api.github.com/app/hook/deliveries?per_page=100&cursor={p}'
        session = Session([Response(body=page, next_url=url(p + 1)) for p, page in enumerate(pages)])
        github = redeliver.GitHub(1, 'PEM', session, clock=lambda: NOW)
        read, short = github.deliveries(NOW - 6 * 3600)
        self.assertEqual((len(session.calls), short), (31, None))
        self.assertEqual([guid for guid, _ in redeliver.failed(read, NOW - 6 * 3600)], ['regate'])

    def test_a_read_cut_short_by_the_guard_says_so(self):
        url = 'https://api.github.com/app/hook/deliveries?cursor=next'
        session = Session([Response(body=[attempt(i, f'g{i}', 1, 200)], next_url=url) for i in range(3)])
        with unittest.mock.patch.object(redeliver, 'PAGES', 3):
            read, short = redeliver.GitHub(1, 'PEM', session, clock=lambda: NOW).deliveries(NOW - 6 * 3600)
        self.assertEqual((len(read), short), (3, at(1)))

    def test_an_installation_token_is_kept_until_near_its_end(self):
        clock = [NOW]
        stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        pull = {'state': 'open', 'head': {'sha': HEAD}}
        session = Session([Response(201, {'token': 't1', 'expires_at': stamp(NOW + 3600)}), Response(body=pull),
                           Response(body=pull), Response(201, {'token': 't2', 'expires_at': stamp(NOW + 7000)}),
                           Response(body=pull), Response(404, {'message': 'Not Found'})])
        github = redeliver.GitHub(1, 'PEM', session, clock=lambda: clock[0])
        github.pull(7, 'kristofk/psionic', 84)
        github.pull(7, 'kristofk/psionic', 84)
        clock[0] = NOW + 3400  # within five minutes of t1's end
        github.pull(7, 'kristofk/psionic', 84)
        self.assertIsNone(github.branch_head(7, 'kristofk/psionic', 'feature/x y'))
        self.assertEqual([c[0] + ' ' + c[1] + ' ' + c[2] for c in session.calls], [
            'POST https://api.github.com/app/installations/7/access_tokens Bearer signed',
            'GET https://api.github.com/repos/kristofk/psionic/pulls/84 token t1',
            'GET https://api.github.com/repos/kristofk/psionic/pulls/84 token t1',
            'POST https://api.github.com/app/installations/7/access_tokens Bearer signed',
            'GET https://api.github.com/repos/kristofk/psionic/pulls/84 token t2',
            'GET https://api.github.com/repos/kristofk/psionic/git/ref/heads/feature/x%20y token t2'])


class Start(unittest.TestCase):
    def test_nothing_starts_outside_web_s_pod(self):
        self.assertIsNone(redeliver.start(environ={}, key_path='/nonexistent'))
        self.assertIsNone(redeliver.start(environ={'ZUUL_GITHUB_APP_ID': '1'}, key_path='/nonexistent'))

    def test_looks_start_once_web_is_ready_and_survive_a_failed_look(self):
        ready = iter([Response(503), OSError('refused'), Response(200)])

        class ReadySession:
            def get(self, url, timeout):
                assert url == 'http://127.0.0.1:9091/health/ready'
                answer = next(ready)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        looks, sleeps = [], []

        class Looker:
            def look(self):
                looks.append(len(sleeps))
                if len(looks) == 1:
                    raise OSError('GitHub down')
                if len(looks) == 2:
                    raise SystemExit

        with self.assertLogs('zuul.aid.Redeliver', 'WARNING'), self.assertRaises(SystemExit):
            redeliver.run(Looker(), ReadySession(), sleep=sleeps.append)
        self.assertEqual(sleeps, [10, 10, 300])
        self.assertEqual(looks, [2, 3])


if __name__ == '__main__':
    unittest.main()
