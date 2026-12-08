import json
from dataclasses import replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aishell.check_sandbox import PublicCheck
from aishell.core import Config
from aishell.edit import read_edit_target
from evaluation.adaptive import _include_companions, _locate_requirements, requirement_groups, solve
from evaluation.harbor_tasks import TaskProfile


def reply(data):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(data)}}]}


def observation(**checks):
    return {'status': 'finished', 'checks': {name: {'status': status, 'stderr': name, 'stdout': ''}
                                              for name, status in checks.items()}}


class AdaptiveEditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        files = {'logic.py': 'def label(value):\n    return value\n', 'guide.md': '# Labels\n',
                 'rules.md': 'Keep casing.\n'}
        for name, text in files.items():
            (self.root / name).write_text(text, encoding='utf-8')
        self.profile = TaskProfile('manifest', 'instruction', 'raw', PurePosixPath('/app'),
                                   ('logic.py', 'guide.md'), ('rules.md',), public_checks=(
                                       PublicCheck('existing', ('python3', 'verify.py')),
                                       PublicCheck('requested', ('python3', 'examples.py')),
                                   ))
        self.progress = {'model_requests': 0, 'usage': {}}
        self.plan = reply({'items': [{'behavior': 'Normalize spaces', 'paths': ['logic.py'],
                                      'verification': 'Spaces disappear and casing remains.'},
                                     {'behavior': 'Document usage', 'paths': ['guide.md'],
                                      'verification': 'Guide includes a usage example.'}]})
        self.draft = reply({'files': [{'path': 'logic.py', 'edits': [{'old': 'return value',
                                                                       'new': 'return value.strip()'}]}]})
        self.revision = reply({'files': [{'path': 'guide.md', 'edits': [{'old': '# Labels',
                                                                         'new': '# Labels\n\nExample: label(" X ")'}]}]})

    async def run_solver(self, responses, observations, profile=None, *, grouped=False):
        profile = profile or self.profile
        targets = tuple(read_edit_target(self.root, name) for name in profile.editable)
        references = tuple(read_edit_target(self.root, name) for name in profile.reference)

        async def call(progress, phase, function, *args, **kwargs):
            progress['model_requests'] += 1
            return function(*args, **kwargs)

        with patch('aishell.core._post_json', side_effect=responses) as model, patch(
                'evaluation.adaptive.run_public_checks', side_effect=observations) as checks:
            updates = await solve(Config(api_key='pretend-test-credential'), 'Trim labels and document usage.',
                                  targets, references, profile, 'cached-image', self.progress, call, grouped=grouped)
        requests = [json.loads(entry.args[1]['messages'][-1]['content']) for entry in model.call_args_list]
        return updates, requests, checks

    async def test_reviews_all_deliverables_and_keeps_verified_cross_file_repair(self):
        updates, requests, checks = await self.run_solver([self.plan, self.draft, self.revision], [
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='passed'),
        ])
        self.assertEqual(set(updates), {'logic.py', 'guide.md'})
        self.assertEqual(checks.call_count, 3)
        self.assertIn('value.strip()', requests[2]['editable']['logic.py'])
        self.assertIn('"requested"', requests[2]['requirement'])
        self.assertEqual(requests[0]['read_only'], {'rules.md': 'Keep casing.\n'})
        self.assertEqual(requests[1]['checklist'], requests[2]['checklist'])
        self.assertEqual(self.progress['adaptive']['decision'], 'publish_reviewed')
        self.assertEqual((self.root / 'guide.md').read_text(), '# Labels\n')

    async def test_first_draft_regression_is_not_written_after_unsuccessful_review(self):
        updates, _, _ = await self.run_solver([self.plan, self.draft, self.revision], [
            observation(existing='passed', requested='failed'),
            observation(existing='failed', requested='passed'),
            observation(existing='failed', requested='passed'),
        ])
        self.assertEqual(updates, {})
        self.assertEqual(self.progress['adaptive']['decision'], 'keep_original_after_regression')

    async def test_invalid_plan_or_draft_does_not_expand_scope_or_model_budget(self):
        invalid_plan = reply({'items': [{'behavior': 'Bad target', 'paths': ['../unknown.py'],
                                         'verification': 'Unknown file.'}]})
        invalid_draft = reply({'files': [{'path': '../unapproved.py', 'edits': []}]})
        updates, requests, checks = await self.run_solver([invalid_plan, invalid_draft, self.draft], [
            observation(existing='passed', requested='failed'), observation(existing='passed', requested='passed'),
        ])
        self.assertEqual(set(updates), {'logic.py'})
        self.assertEqual(len(requests), 3)
        self.assertEqual(checks.call_count, 2)
        self.assertNotIn('checklist', requests[1])
        self.assertIn('correction', requests[2])

    async def test_plan_keeps_deliverables_when_paths_repeat_or_include_read_only_context(self):
        plan = reply({'items': [{'behavior': 'Keep capitalization',
                                 'paths': ['logic.py', 'rules.md', 'logic.py'],
                                 'verification': 'Compare with rules.md.'}]})
        no_revision = reply({'files': []})
        _, requests, _ = await self.run_solver([plan, self.draft, no_revision], [
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='passed'),
        ])
        self.assertEqual(requests[1]['checklist'][0]['paths'], ['logic.py'])
        self.assertEqual(requests[1]['checklist'][0]['verification'], 'Compare with rules.md.')
        self.assertEqual(requests[1]['read_only'], {'rules.md': 'Keep casing.\n'})

    def test_stages_can_reuse_files_while_preserving_an_atomic_requirement(self):
        items = [{'paths': ['entry.py', 'state.py']}, {'paths': ['entry.py', 'render.py']}, {'paths': []}]
        self.assertEqual(requirement_groups(items), [({1}, {'entry.py', 'state.py'}), ({2}, {'entry.py', 'render.py'})])

    def test_resolves_workspace_paths_and_keeps_header_and_implementation_in_scope(self):
        paths = ['include/parser.h', 'src/parser.cc', 'other/parser.cc', 'tests/regression_test.cc']
        for name in paths:
            file = self.root / name
            file.parent.mkdir(exist_ok=True)
            file.write_text('#include "parser.h"\n' if name == 'src/parser.cc' else '// Existing source\n')
        editable = [read_edit_target(self.root, path) for path in paths]
        items = [{'paths': [], 'behavior': 'Parse chunks', 'verification': 'Check fragments.'},
                 {'paths': [], 'behavior': 'Add examples', 'verification': 'Run checks.'},
                 {'paths': [], 'behavior': 'Preserve fixture', 'verification': 'Check file scope.'}]
        missing = {1: ['/app/project/include/parser.h', '/app/project/src/parser.cc'],
                   2: ['/app/project/tests/regression_test.cc'],
                   3: ['/app/other/tests/regression_test.cc', '/app/project/elsewhere/regression_test.cc']}
        _locate_requirements(items, missing, editable, PurePosixPath('/app/project'))
        self.assertEqual([item['paths'] for item in items], [paths[:2], [paths[3]], []])
        items[0]['paths'].remove('src/parser.cc')
        _include_companions(items, editable)
        self.assertEqual([item['paths'] for item in items], [paths[:2], [paths[3]], []])

    async def test_recovers_unknown_location_and_renumbers_shared_file_after_each_stage(self):
        plan = reply({'items': [
            {'behavior': 'Trim at label', 'paths': ['missing.py'], 'verification': 'Check padded input.'},
            {'behavior': 'Keep uppercase result', 'paths': ['logic.py'], 'verification': 'Check display case.'},
            {'behavior': 'Preserve Markdown style', 'paths': ['../outside.py'], 'verification': 'Inspect prose.'},
        ]})
        stage_one = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [2, 2], 'new': '    stripped = value.strip()\n    return stripped'},
        ]}]})
        stage_two = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [3, 3], 'new': '    return stripped.upper()'},
        ]}]})
        final = reply({'files': []})
        updates, requests, _ = await self.run_solver([plan, stage_one, stage_two, final], [
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='passed'),
        ], grouped=True)
        self.assertIn('3 |     return stripped', requests[2]['editable']['logic.py'])
        self.assertEqual(updates, {'logic.py': b'def label(value):\n    stripped = value.strip()\n    return stripped.upper()\n'})
        self.assertEqual(self.progress['adaptive']['path_resolution'], [
            {'item': 1, 'recovered': ['logic.py'], 'needs_location': False},
            {'item': 3, 'recovered': [], 'needs_location': True},
        ])
        self.assertEqual(len(requests[-1]['checklist']), 3)

    async def test_groups_retry_in_scope_and_review_each_deliverable(self):
        invalid = reply({'files': [{'path': 'logic.py', 'edits': [{'old': 'value', 'new': 'other'}]}]})
        assessment = reply({'files': [], 'draft_review': [
            {'item': 1, 'status': 'supported', 'path': 'logic.py', 'reason': 'Whitespace is stripped.'},
            {'item': 2, 'status': 'supported', 'path': 'guide.md', 'reason': 'The usage example appears.'},
        ]})
        partial = observation(existing='passed', requested='failed')
        partial['checks']['requested']['stderr'] = 'Usage example missing. pretend-test-credential'
        updates, requests, checks = await self.run_solver([
            self.plan, self.draft, invalid, self.revision, assessment,
        ], [
            observation(existing='passed', requested='failed'),
            partial,
            observation(existing='passed', requested='passed'),
        ], grouped=True)
        self.assertEqual(set(updates), {'logic.py', 'guide.md'})
        self.assertEqual(len(requests), 5)
        self.assertEqual(set(requests[1]['editable']), {'logic.py'})
        self.assertEqual(set(requests[2]['editable']), {'guide.md'})
        self.assertIn('value.strip()', requests[2]['read_only']['logic.py'])
        self.assertIn('Usage example missing. [redacted]', requests[2]['requirement'])
        self.assertNotIn('pretend-test-credential', json.dumps(requests))
        self.assertIn('correction', requests[3])
        self.assertEqual([set(call.args[2]) for call in checks.call_args_list],
                         [set(), {'logic.py'}, {'logic.py', 'guide.md'}])
        report = self.progress['adaptive']
        self.assertEqual([item['status'] for item in report['draft_review']], ['supported', 'supported'])
        self.assertEqual([item['touched_paths'] for item in report['final_requirements']], [['logic.py'], ['guide.md']])

    async def test_group_regression_retains_the_last_verified_checkpoint(self):
        no_revision = reply({'files': [], 'draft_review': [
            {'item': 1, 'status': 'supported', 'path': 'unknown.py', 'reason': 'Unsubstantiated.'},
        ]})
        updates, requests, _ = await self.run_solver([self.plan, self.draft, self.revision, no_revision], [
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='passed'),
            observation(existing='passed', requested='failed'),
        ], grouped=True)
        self.assertEqual(set(updates), {'logic.py'})
        report = self.progress['adaptive']
        self.assertEqual(report['decision'], 'publish_last_verified_group')
        self.assertEqual(report['review_base'], 'last_verified_group')
        self.assertEqual(requests[-1]['editable']['guide.md'], '1 | # Labels')
        self.assertIn('"staged": false', requests[-1]['requirement'])
        self.assertEqual(report['groups'][1]['dropped_checks'], ['requested'])
        self.assertEqual(report['draft_review'], [{'item': 1, 'status': 'unreported'}, {'item': 2, 'status': 'unreported'}])

    async def test_invalid_final_edit_can_retry_without_changing_staged_sources(self):
        broken_review = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [2, 2], 'new': '    return ('},
        ]}]})
        fixed_review = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [2, 2], 'new': '    return value.strip().upper()'},
        ]}]})
        updates, requests, _ = await self.run_solver([
            self.plan, self.draft, self.revision, broken_review, fixed_review,
        ], [
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='failed'),
            observation(existing='passed', requested='passed'),
        ], grouped=True)
        self.assertEqual(requests[-1]['editable'], requests[-2]['editable'])
        self.assertIn('Python 语法', requests[-1]['correction'])
        self.assertIn(b'value.strip().upper()', updates['logic.py'])
        self.assertEqual(self.progress['adaptive']['decision'], 'publish_reviewed')

    async def test_review_reuses_failed_behavior_output_and_keeps_better_candidate(self):
        profile = replace(self.profile, public_checks=(*self.profile.public_checks,
                                                         PublicCheck('edge', ('python3', 'boundary.py'))))
        first_review = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [2, 2], 'new': '    return value.strip().upper()'},
        ]}]})
        broken_retry = reply({'files': [{'path': 'logic.py', 'edits': [
            {'lines': [2, 2], 'new': '    return ""'},
        ]}]})
        original = observation(existing='passed', requested='failed', edge='failed')
        original['checks']['edge']['stderr'] = 'Original boundary input failed.'
        reviewed = observation(existing='passed', requested='passed', edge='failed')
        reviewed['checks']['edge']['stderr'] = 'Reviewed candidate still fails on an empty value.'
        updates, requests, _ = await self.run_solver([
            self.plan, self.draft, self.revision, first_review, broken_retry, reply({'files': []}),
        ], [original, original, original, reviewed,
            observation(existing='passed', requested='failed', edge='passed')], profile=profile, grouped=True)
        self.assertIn('Original boundary input failed.', requests[0]['requirement'])
        self.assertIn('Reviewed candidate still fails on an empty value.', requests[-1]['requirement'])
        self.assertIn('return value.strip().upper()', requests[-1]['editable']['logic.py'])
        self.assertIn(b'return value.strip().upper()', updates['logic.py'])
        self.assertEqual(self.progress['adaptive']['decision'], 'publish_reviewed')

    async def test_three_stages_keep_one_format_retry_and_final_review(self):
        plan = reply({'items': [{'behavior': f'Deliver behavior {n}', 'paths': ['logic.py'],
                                 'verification': 'Inspect result.'} for n in range(1, 6)]})

        def edit(location, content):
            return reply({'files': [{'path': 'logic.py', 'edits': [{'lines': [location, location], 'new': content}]}]})

        done = reply({'files': []})
        updates, requests, _ = await self.run_solver([
            plan, edit(99, '    return value'), edit(2, '    return value.strip()'),
            edit(2, '    return value.strip().upper()'), edit(2, '    return value.strip().upper() + "!"'), done,
        ], [observation(existing='passed', requested='failed')] * 4, grouped=True)
        self.assertEqual(len(requests), 6)
        self.assertIn('[99, 99]', requests[2]['correction'])
        self.assertIn('2 |     return value.strip()', requests[3]['editable']['logic.py'])
        self.assertEqual(len(requests[-1]['checklist']), 5)
        self.assertIn(b'upper() + "!"', updates['logic.py'])
        self.assertEqual([row.get('format_retried', False) for row in self.progress['adaptive']['groups']],
                         [True, False, False])
