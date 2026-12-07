import hashlib
import json

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as p


def test_finalize_bounds_sources_keeps_full_conditions_and_accepted_prior(tmp_path):
    pool = []
    for number in range(3):
        card = tmp_path / f'card{number}.json'
        card.write_text(json.dumps({'paper_identity': {'title': f'Study {number}'},
                        'general_understanding': {'findings': [{'finding': 'Result ' * 800, 'conditions': 'sample condition'}]},
                        'review_planning': {'planning_summary': 'Specific comparison'}}), encoding='utf-8')
        pool.append({'_paper_id': f'paper{number}', '_source_handle': f'P{number:04}',
                     'title': f'Study {number}', 'card_path': str(card)})
    prior = {'paper_id': 'paper1', 'question_material': [{'explanation': 'Accepted earlier result', 'conditions': 'earlier setting'}], 'status': 'partial'}
    result = p._finalize_source_materials(
        [{'inventory_origin': 'material_update', 'source_handle': 'P0000'}], pool,
        {'paper1': prior}, [{'directed_results': [{'status': 'failed', 'paper_id': 'paper1'}]}],
        [{'paper_id': 'paper1'}],
    )
    assert [row['source_handle'] for row in result] == ['P0000', 'P0001']
    assert result[1]['deep_read_material']['question_material'] == prior['question_material']
    assert result[1]['study_summary_A']['findings'][0]['finding'] == 'Result ' * 800
    assert result[1]['study_summary_A']['findings'][0]['conditions'] == 'sample condition'
    assert result[1]['deep_read_material']['status'] == 'partial'


def producer_fixture(tmp_path, stage="level2_tools"):
    cfg = p.ProgressivePlannerConfig(topic_id='review', pool_path=tmp_path/'pool', plan_path=tmp_path/'plan', output_dir=tmp_path)
    engine = p.ProgressiveReviewPlanner(cfg, planner=lambda *args: None)
    inputs = {'phase': 'level2', 'material': {'finding': 'supplied result', 'conditions': 'setting'}, 'reader_model': cfg.reader_model}
    contract = engine._cache_contract(stage, inputs)
    result = {'status': 'complete', 'directed_results': [{'status': 'partial'}, {'status': 'failed', 'error': 'SupervisionError'}]}
    path = tmp_path/'stages'/f'{stage}.json'
    path.parent.mkdir()
    path.write_text(json.dumps(result), encoding='utf-8')
    manifest = tmp_path/'reuse.json'
    manifest.write_text(json.dumps({'schema': 'progressive.level2_producer_reuse.v1' if stage == 'level2_tools' else 'progressive.tool_producer_reuse.v1', 'topic_id': 'review',
                        'stage': stage, 'input_sha256': p._authority_digest(inputs),
                        'cache_contract': contract, 'output_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}), encoding='utf-8')
    object.__setattr__(cfg, 'level2_producer_reuse_manifest' if stage == 'level2_tools' else 'chapters_producer_reuse_manifest', manifest)
    state = {'completed_stages': [stage], 'stage_inputs': {stage: inputs}, 'stage_cache_contracts': {stage: contract}}
    return engine, state, inputs, result, path


@pytest.mark.parametrize("stage", ["level2_tools", "chapters_tools"])
def test_explicit_completed_producer_uses_native_stage_and_retains_failed_partial(tmp_path, stage):
    engine, state, inputs, result, _ = producer_fixture(tmp_path, stage)
    assert engine._explicit_tool_producer_reuse(stage, inputs, state)
    def forbidden():
        pytest.fail('producer must not run again')
    assert engine._stage(stage, forbidden, resume=True, state=state, cache_inputs=inputs) == result
    assert state['stage_inputs'][stage] == inputs


@pytest.mark.parametrize('stage', ['level2_tools', 'chapters_tools'])
@pytest.mark.parametrize('change', ['conditions', 'model', 'output'])
def test_explicit_reuse_rejects_scientific_model_or_output_changes(tmp_path, change, stage):
    engine, state, inputs, _, path = producer_fixture(tmp_path, stage)
    modified = json.loads(json.dumps(inputs))
    if change == 'conditions':
        modified['material']['conditions'] = 'different setting'
    elif change == 'model':
        modified['reader_model'] = 'different model'
    else:
        path.write_text('{}', encoding='utf-8')
    with pytest.raises(p.ProgressivePlanError, match='contract_mismatch'):
        engine._explicit_tool_producer_reuse(stage, modified, state)


def test_finalize_exact_references_expand_without_scientific_loss():
    material = {'finding': 'complete finding ' * 300, 'conditions': ['specific setting', 'constraint']}
    payload = {'first': material, 'second': material}
    messages = p._messages_for('finalize_chapter_scope', payload)
    user = next(row['content'] for row in messages if row['role'] == 'user')
    shared, _ = json.JSONDecoder().raw_decode(user[user.index('\n{') + 1:])
    assert shared['first'] == material
    assert shared['second'] == {'$ref': '#/first'}
    assert 'failed or rejected reading attempt' in messages[0]['content']
    assert 'user-defined scope' in messages[0]['content']
