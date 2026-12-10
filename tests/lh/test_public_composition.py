"""Exercise a public producer/consumer contract that its individual checks miss."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest
from partial_review_support import Project, Script, probe, run_hosted


ROUND_TRIP = "Reading a record produced by the writer must recover the original fields, including embedded separators."
WRITE = "write_row emits a single record from a list of fields."
READ = "read_row returns the ordered fields of a record."
BRANCH = "Work on a new branch from main and commit the change."
USUAL_WRITE = probe("from rows import write_row\nassert write_row(['a', 'b']) == 'a|b'\n")
USUAL_READ = probe("from rows import read_row\nassert read_row('a|b') == ['a', 'b']\n")
COMPOSED = probe(
    "from rows import write_row, read_row\n"
    "fields = ['north|east', 'west']\n"
    "assert read_row(write_row(fields)) == fields, 'reader lost an embedded separator'\n"
)
BAD = (
    "from urllib.parse import quote\n\n"
    "def write_row(fields):\n    return '|'.join(quote(field, safe='') for field in fields)\n\n"
    "def read_row(record):\n    return record.split('|')\n"
)
GOOD = BAD.replace('import quote', 'import quote, unquote').replace(
    "return record.split('|')", "return [unquote(field) for field in record.split('|')]"
)
PROJECT = Project(
    task=' '.join((WRITE, READ, "Separate plain fields with |.", ROUND_TRIP, BRANCH)),
    files={'README.md': '# Row interchange\n\nPlain records separate fields with |.\n',
           'rows.py': '"""Public row interchange API."""\n'},
    draft_path='rows.py', companions={}, criteria={'writer': WRITE, 'reader': READ, 'branch': BRANCH},
    checks={'writer': USUAL_WRITE, 'reader': USUAL_READ}, located='rows.py',
    anchors=('README.md:1-3', 'rows.py:1'),
)


def proposal(command: str = COMPOSED, quote: str = ROUND_TRIP, peers: tuple[str, ...] = ('writer',)) -> str:
    rows = [{'criterion_id': 'reader', 'uses_criterion_ids': list(peers), 'command': command, 'observation': quote}]
    return '<pact-coverage-counterexample>' + json.dumps(rows) + '</pact-coverage-counterexample>'


@pytest.mark.asyncio
@pytest.mark.parametrize('draft,expected_turns', [(BAD, 2), (GOOD, 1)], ids=['bad-draft-repaired', 'good-draft-kept'])
async def test_public_flow_is_checked_on_the_delivered_draft(tmp_path, draft, expected_turns):
    run = await run_hosted(tmp_path, Script(
        project=PROJECT, first_draft=draft, later_drafts=(GOOD if draft == BAD else BAD,),
        reviewed=('writer', 'reader'), counterexample_reply=proposal(),
    ))
    assert run.exit_code == 0
    assert run.feedback['coverage']['registered'] == ['suite-ac2-check101']
    assert len(run.worker.author_prompts) == expected_turns
    if draft == BAD:
        assert 'reader lost an embedded separator' in run.worker.author_prompts[-1]
    assert run.feedback['review']['unverified_criteria'] == ['branch']
    assert len(run.worker.coverage_review_prompts) == 1
    assert run.delivered_words() == GOOD
    for command in (USUAL_WRITE, USUAL_READ, COMPOSED):
        subprocess.run(command, cwd=run.repository, shell=True, check=True, timeout=15)


@pytest.mark.parametrize(('reply', 'reason'), [
    (proposal(quote='embedded separators'), 'not_grounded'),
    (proposal(peers=('unknown',)), 'unreviewed_criterion'),
    (proposal(peers=('reader',)), 'malformed'),
    (proposal(command=USUAL_WRITE), 'duplicate_command'),
])
def test_composed_proposal_needs_original_ground_and_distinct_reviewed_inputs(reply, reason):
    from jiuwenswarm.lh.coverage_counterexample import proposals

    accepted, refused = proposals(reply, criteria={'reader': READ, 'writer': WRITE},
                                  commands={'writer': [USUAL_WRITE], 'reader': [USUAL_READ]}, grounds=(PROJECT.task,))
    assert accepted == []
    assert refused == [{'criterion_id': 'reader', 'reason': reason}]


@pytest.mark.asyncio
async def test_unpromised_encoding_does_not_send_a_correct_draft_back(tmp_path):
    specific_encoding = probe(
        "from rows import write_row, read_row\n"
        "fields = ['north|east', 'west']\n"
        "record = write_row(fields)\n"
        "assert read_row(record) == fields\n"
        "assert record == r'north\\|east|west'\n"
    )
    run = await run_hosted(tmp_path, Script(
        project=PROJECT, first_draft=GOOD, later_drafts=(BAD,), reviewed=('writer', 'reader'),
        counterexample_reply=proposal(command=specific_encoding), counterexample_reviews={'reader': COMPOSED},
    ))
    assert run.exit_code == 0
    (audit,) = run.worker.coverage_review_prompts
    assert json.dumps(USUAL_WRITE) in audit
    assert json.dumps(USUAL_READ) in audit
    assert PROJECT.task in audit
    assert ROUND_TRIP in audit
    assert run.feedback['coverage']['status'] == 'not_approved'
    assert run.feedback['coverage']['reviews'][0]['status'] == 'other_command'
    assert run.feedback['coverage']['registered'] == []
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == GOOD
    assert subprocess.run(specific_encoding, cwd=run.repository, shell=True, timeout=15).returncode != 0
    subprocess.run(COMPOSED, cwd=run.repository, shell=True, check=True, timeout=15)


@pytest.mark.asyncio
async def test_independent_public_operations_do_not_require_a_round_trip(tmp_path):
    independent = replace(PROJECT, task=' '.join((WRITE, READ, 'Separate plain fields with |.', BRANCH)))
    run = await run_hosted(tmp_path, Script(
        project=independent, first_draft=BAD, later_drafts=(GOOD,), reviewed=('writer', 'reader'),
        counterexample_reply=proposal(quote=READ), counterexample_reviews={'reader': None},
    ))
    assert run.exit_code == 0
    (audit,) = run.worker.coverage_review_prompts
    assert independent.task in audit
    assert ROUND_TRIP not in audit
    assert json.dumps(USUAL_WRITE) in audit and json.dumps(USUAL_READ) in audit
    assert run.feedback['coverage']['reviews'][0]['status'] == 'unavailable'
    assert run.feedback['coverage']['registered'] == []
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == BAD
    for command in (USUAL_READ, USUAL_WRITE):
        subprocess.run(command, cwd=run.repository, shell=True, check=True, timeout=15)
    assert subprocess.run(COMPOSED, cwd=run.repository, shell=True, timeout=15).returncode != 0


@pytest.mark.asyncio
@pytest.mark.parametrize('revised', [None, 'suite-ac1-check1', 'suite-ac2-check101'],
                         ids=['same-review', 'producer-method-changed', 'composition-command-changed'])
async def test_resumed_work_uses_only_the_composition_its_review_approved(tmp_path, revised):
    from jiuwenswarm.lh.coverage_counterexample import approval_record
    from jiuwenswarm.lh.partial_review_feedback import recorded_coverage
    from jiuwenswarm.pact_core.runtime import WorkRuntime

    def revise_method_on_restart(number, controller):
        if number != 2 or revised is None:
            return
        args = controller._args
        runtime = WorkRuntime(args.workdir, worktree_root=args.worktree_root)
        state = runtime.read_work(args.work_id)
        command = (
            probe("from rows import write_row\nassert write_row(['n', 's']) == 'n|s'\n")
            if revised == 'suite-ac1-check1'
            else probe("from rows import write_row\nassert write_row(['n|s']) == r'n\\|s'\n")
        )
        state = runtime.register_checks(
            state.work_id, expected_revision=state.revision,
            checks=[{'name': revised, 'command': command, 'requirement': state.contract['goal']}],
            reason='A later review revised this public method.',
        )
        controller._args = replace(args, expected_revision=state.revision)

    run = await run_hosted(tmp_path, Script(
        project=PROJECT, first_draft=GOOD, later_drafts=(BAD,), reviewed=('writer', 'reader'),
        counterexample_reply=proposal(),
    ), invocations=2, before_invocation=revise_method_on_restart)

    assert run.exit_code == 0
    first, second = (report['long_horizon']['partial_review_feedback'] for report in run.reports)
    check = 'suite-ac2-check101'
    assert first['coverage']['registered'] == [check]
    expected = {'suite-ac1-check1', 'suite-ac2-check1'}
    if revised is None:
        expected.add(check)
        carried = [
            {'id': f'ac{index}-check1', 'criterion_id': criterion, 'criterion_index': index,
             'criterion_text': PROJECT.criteria[criterion], 'command': PROJECT.checks[criterion]}
            for index, criterion in enumerate(('writer', 'reader'), 1)
        ]
        (restored,) = recorded_coverage(first, carried, state=run.state)
        assert (restored['uses_criterion_ids'], restored['observation']) == (['writer'], ROUND_TRIP)
        (saved,) = first['coverage']['checks']
        other_approval = approval_record('approved', USUAL_READ)
        for approval in (other_approval, {**saved['approval'], **other_approval}):
            swapped = {**saved, 'command': USUAL_READ, 'approval': approval}
            assert recorded_coverage({'coverage': {'checks': [swapped]}}, carried, state=run.state) == []
        assert recorded_coverage(first, carried[1:], state=run.state) == []
        different_contract = replace(run.state, contract={**run.state.contract, 'goal': ' '.join((WRITE, READ))})
        assert recorded_coverage(first, carried, state=different_contract) == []
    assert {row['name'] for row in second['checks']} == expected
    assert set(second['selected']['observation']['checks']) == expected
    assert run.finished['partial_review_feedback'].get('coverage_checks', 0) == (1 if revised is None else 0)
    assert len(run.worker.coverage_review_prompts) == 1
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == GOOD


def test_legacy_approvals_keep_their_registered_method_and_owner():
    from types import SimpleNamespace

    from jiuwenswarm.lh.coverage_counterexample import approval_record
    from jiuwenswarm.lh.partial_review_feedback import recorded_coverage

    carried, saved, definitions = [], [], []
    methods = {
        'writer': probe("from rows import write_row\nassert write_row(['x']) == 'x'\n"),
        'reader': probe("from rows import read_row\nassert read_row('x') == ['x']\n"),
    }
    for index, (criterion, command) in enumerate(methods.items(), 1):
        identity = {'criterion_id': criterion, 'criterion_text': PROJECT.criteria[criterion], 'criterion_index': index}
        carried.append({**identity, 'id': f'ac{index}-check1', 'command': PROJECT.checks[criterion]})
        added_id = f'ac{index}-check101'
        saved.append({**identity, 'id': added_id, 'command': command, 'approval': approval_record('approved', command)})
        definitions.append({'name': 'suite-' + added_id, 'command': command, 'disposition': 'pending',
                            'requirement': PROJECT.task, 'files': {}})
    state = SimpleNamespace(checks=definitions, contract={'goal': PROJECT.task})

    def restored(rows):
        return recorded_coverage({'coverage': {'checks': rows}}, carried, state=state)

    assert [row['id'] for row in restored(saved)] == [row['id'] for row in saved]
    for row, other in ((saved[0], saved[1]), (saved[1], saved[0])):
        swapped = {**row, 'command': other['command'], 'approval': other['approval']}
        assert restored([swapped]) == []
        assert restored([{**swapped, 'id': other['id']}]) == []


@pytest.mark.asyncio
async def test_replaced_round_trip_can_be_proposed_again_after_only_a_smoke_check_passes(tmp_path, monkeypatch):
    from jiuwenswarm.pact_core.runtime import WorkRuntime

    register = WorkRuntime.register_checks

    def revise_writer(runtime, work_id, *, expected_revision, checks, reason):
        state = register(runtime, work_id, expected_revision=expected_revision, checks=checks, reason=reason)
        if any(row['name'] == 'suite-ac1-check1' and row['command'] == COMPOSED for row in checks):
            state = register(
                runtime, work_id, expected_revision=state.revision,
                checks=[{'name': 'suite-ac1-check1', 'command': USUAL_WRITE, 'requirement': state.contract['goal']}],
                reason='Replace the writer method with a direct smoke check of its own operation.',
            )
        return state

    monkeypatch.setattr(WorkRuntime, 'register_checks', revise_writer)
    run = await run_hosted(tmp_path, Script(
        project=PROJECT, first_draft=BAD, later_drafts=(GOOD,), reviewed=('writer', 'reader'),
        checks={'writer': COMPOSED}, counterexample_reply=proposal(),
    ))
    assert run.exit_code == 0
    (question,) = run.worker.coverage_prompts
    methods = json.JSONDecoder().raw_decode(
        question.split('Independently reviewed criteria and their registered commands:\n', 1)[1]
    )[0]
    assert {row['criterion_id']: row['registered_commands'] for row in methods} == {
        'writer': [USUAL_WRITE], 'reader': [USUAL_READ],
    }
    assert run.feedback['coverage']['registered'] == ['suite-ac2-check101']
    (audit,) = run.worker.coverage_review_prompts
    producers = json.JSONDecoder().raw_decode(
        audit.split('Reviewed producer criteria and their registered public commands:\n', 1)[1]
    )[0]
    assert producers[0]['registered_commands'] == [USUAL_WRITE]
    assert 'reader lost an embedded separator' in run.worker.author_prompts[1]
    assert run.delivered_words() == GOOD
