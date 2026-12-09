"""The scheduler's enqueue reasons at INFO (#2943), through Zuul 14.3.0's own logging setup and adapters.

Each message below is the upstream 14.3.0 call as written (preformatted with % or f-string, or with arguments), with the
logger and event annotation upstream uses. The setup is the foreground scheduler's: dictConfig of the default server
configuration, applied again as a reconfiguration command does.
"""
import io
import logging
import logging.config
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

fixtures = Path(__file__).resolve().parent
sys.path.insert(0, str(fixtures.parents[2] / 'deploy/zuul/server/scheduler'))
import reasons  # noqa: E402

scope = {}
exec((fixtures / 'logging_14_3.py').read_text(), scope)
CONFIG = scope['_DEFAULT_SERVER_LOGGING_CONFIG']
annotated = scope['get_annotated_logger']

EVENT = 'e506573c-f209-11f1-98f3-4a813009cb69'
CHANGE = '<Change 0x7f kristofk/psionic 78,0d6042d50629b313c872e52112133001d533ffa1>'
GATE = 'zuul.Pipeline.psionic.gate'


class Scheduler:
    """zuul.cmd.scheduler.Scheduler's logging setup: ZuulApp.setup_logging without log_config, in the foreground."""
    def setup_logging(self, section, parameter):
        logging.config.dictConfig(CONFIG)


class Reasons(unittest.TestCase):
    def setUp(self):
        self.factory = logging.getLogRecordFactory()
        self.stdout = io.StringIO()
        self.out = patch('sys.stdout', self.stdout)
        self.out.start()
        # The pipeline managers' loggers exist before a reconfiguration resets them.
        logging.getLogger(GATE)
        self.app = type('Scheduler', (Scheduler,), {})
        reasons.install(self.app)
        self.app().setup_logging('scheduler', 'log_config')

    def tearDown(self):
        self.out.stop()
        logging.setLogRecordFactory(self.factory)

    def lines(self):
        return self.stdout.getvalue().splitlines()

    def assertLogged(self, level, name, text):
        found = [line for line in self.lines() if f' {level} {name}: ' in line and text in line]
        self.assertEqual(len(found), 1, f'{level} {name} {text!r} in {self.lines()}')
        return found[0]

    def assertNotLogged(self, text):
        self.assertFalse([line for line in self.lines() if text in line], self.lines())

    def test_install_says_so_at_info(self):
        self.assertLogged('INFO', 'zuul.Scheduler', 'enqueue reasons and GitHub')

    def test_refusals_of_a_triggered_change_are_info_with_their_event(self):
        log = annotated(logging.getLogger(GATE), EVENT)
        log.debug("Event %s for change %s matched %s "
                  "in pipeline %s" % ('<GithubTriggerEvent comment>', CHANGE, '<GithubEventFilter>', 'gate'))
        log.debug(f"Change {CHANGE} does not match pipeline requirement <GithubRefFilter> because "
                  "Required reviews do not match")
        log.debug("  " + "Change 78,0d6042d in project kristofk/psionic can not be merged"
                  " due to: Github detected a merge conflict")
        log.debug("  " + "Change 77,1 in project kristofk/psionic is needed but can not be merged")
        log.debug("Cycle %s is not ready to be enqueued, ignoring" % [CHANGE])
        log.debug("Change %s is already in pipeline, ignoring" % CHANGE)
        log.debug("Unable to find change queue for change %s in project %s" % (CHANGE, 'kristofk/psionic'))
        log.debug("Change %s is not from a connection known to %s ", CHANGE, '<Pipeline gate>')
        for text in ('matched <GithubEventFilter> in pipeline gate',
                     'because Required reviews do not match',
                     'can not be merged due to: Github detected a merge conflict',
                     'is needed but can not be merged',
                     'is not ready to be enqueued, ignoring',
                     'is already in pipeline, ignoring',
                     'Unable to find change queue for change',
                     'is not from a connection known to <Pipeline gate>'):
            with self.subTest(text=text):
                self.assertIn(f'[e: {EVENT}] ', self.assertLogged('INFO', GATE, text))

    def test_scheduler_drops_are_info(self):
        log = annotated(logging.getLogger('zuul.Scheduler'), EVENT)
        log.debug("Discarding trigger event %s", '<GithubTriggerEvent comment>')
        log.debug("Unable to get change %s from source %s", '78', '<GithubSource>')
        self.assertLogged('INFO', 'zuul.Scheduler', 'Discarding trigger event <GithubTriggerEvent comment>')
        self.assertLogged('INFO', 'zuul.Scheduler', 'Unable to get change 78 from source <GithubSource>')

    def test_github_receipt_of_enqueuing_events_is_info(self):
        log = annotated(logging.getLogger('zuul.GithubEventProcessor'), EVENT)
        for kind in reasons.EVENTS:
            log.debug("Handling %s event with installation id %s", kind, 42)
            self.assertLogged('INFO', 'zuul.GithubEventProcessor', f'Handling {kind} event with installation id 42')
        log.debug('Pull request #%s not found in project %s' % (78, 'kristofk/psionic'))
        self.assertLogged('INFO', 'zuul.GithubEventProcessor', 'Pull request #78 not found in project')

    def test_everything_else_stays_debug_and_unlogged(self):
        gate = annotated(logging.getLogger(GATE), EVENT)
        gate.debug("Considering adding change %s" % CHANGE)
        gate.debug("Event %s for change %s does not match %s "
                   "in pipeline %s because %s" % ('<GithubTriggerEvent comment>', CHANGE,
                                                  '<GithubEventFilter comments: (?i)^\\s*regate\\s*$>', 'gate',
                                                  'Comments do not match'))
        processor = annotated(logging.getLogger('zuul.GithubEventProcessor'), EVENT)
        for kind in ('status', 'check_run', 'push'):
            processor.debug("Handling %s event with installation id %s", kind, 42)
        processor.debug("Refreshed change %s,%s", 78, '0d6042d')
        annotated(logging.getLogger('zuul.Scheduler'), EVENT).debug("Forwarding trigger event %s", '<event>')
        # The GitHub driver's own reason, which the pipeline's line repeats, keeps its level.
        logging.getLogger('zuul.GithubConnection').debug(
            'Change %s can not merge because Github detected a merge conflict', CHANGE)
        for text in ('Considering adding change', 'does not match <GithubEventFilter', 'Handling status event',
                     'Handling check_run event', 'Handling push event', 'Refreshed change', 'Forwarding trigger event',
                     'can not merge because'):
            with self.subTest(text=text):
                self.assertNotLogged(text)

    def test_other_levels_are_untouched(self):
        log = annotated(logging.getLogger(GATE), EVENT)
        log.info("Adding change %s to queue %s in %s" % (CHANGE, '<ChangeQueue>', '<Pipeline gate>'))
        logging.getLogger('zuul.GithubEventProcessor').warning("Unexpected installation_id change for %s. %d -> %d.",
                                                                'kristofk/psionic', 1, 2)
        self.assertLogged('INFO', GATE, 'Adding change')
        self.assertLogged('WARNING', 'zuul.GithubEventProcessor', 'Unexpected installation_id change')

    def test_a_reconfiguration_keeps_the_reasons(self):
        # Each reconfiguration command sets up logging again, which resets every existing zuul.* logger's level.
        self.app().setup_logging('scheduler', 'log_config')
        self.assertEqual(logging.getLogger('zuul.Pipeline').level, logging.DEBUG)
        annotated(logging.getLogger(GATE), EVENT).debug("Change %s is already in pipeline, ignoring" % CHANGE)
        self.assertLogged('INFO', GATE, 'is already in pipeline, ignoring')
        # The factory wraps once, however often logging is set up.
        factory = logging.getLogRecordFactory()
        self.assertTrue(factory.aid_reasons)
        self.assertIsNot(factory, self.factory)
        self.app().setup_logging('scheduler', 'log_config')
        self.assertIs(logging.getLogRecordFactory(), factory)

    def test_without_it_the_reasons_are_lost(self):
        # The defect: upstream's setup alone drops every one of these lines.
        logging.setLogRecordFactory(self.factory)
        Scheduler().setup_logging('scheduler', 'log_config')
        annotated(logging.getLogger(GATE), EVENT).debug("Cycle %s is not ready to be enqueued, ignoring" % [CHANGE])
        self.assertNotLogged('is not ready to be enqueued')


if __name__ == '__main__':
    unittest.main()
