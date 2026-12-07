import copy
import hashlib
import json

from optomind_research.runtime.upgrade3 import progressive_review_plan as p


def payload():
    return {'chapter': {'chapter_id': 'CH01', 'title': 'Synthetic chapter'},
            'research_question': 'Synthetic question',
            'source_materials': [{'source_handle': 'P0001', 'title': 'Synthetic study',
                                  'study_summary_A': {'finding': 'Synthetic finding', 'conditions': 'Synthetic condition'}}]}


def test_ordinary_messages_remain_byte_identical_to_original_contract():
    messages = p._messages_for('chapter_details', payload())
    digest = hashlib.sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    assert digest == 'df7d6d989d4b2bb9cdb2090af15f1fb0ca71c453b55abb2c9410b5ab8c550e4b'


def test_source_batch_has_partial_role_and_unambiguous_case_identity():
    value = payload()
    value['chapter_details_batch'] = {'index': 1, 'count': 3, 'not_full_chapter': True}
    value['planning_revision_mode'] = True
    before = copy.deepcopy(value)
    messages = p._messages_for('chapter_details', value)
    assert '本批局部证据和任务提案' in messages[0]['content']
    assert '不生成完整章' in messages[0]['content']
    assert 'source_handle only' not in messages[0]['content']
    assert 'source_title' in messages[0]['content'] and 'source_title' in messages[1]['content']
    assert value == before
    user = messages[1]['content']
    decoded, _ = json.JSONDecoder().raw_decode(user[user.index('\n{') + 1:])
    assert decoded == before


def test_merge_integrates_batch_proposals_without_requiring_new_evidence():
    value = payload()
    value['chapter_details_merge'] = {'batch_count': 3}
    messages = p._messages_for('chapter_details', value)
    assert '把各批局部提案整合为完整章节' in messages[0]['content']
    assert '不生成完整章' not in messages[0]['content']
    assert 'source_handle only' not in messages[0]['content']
    assert '不得为整章完整性补造' in messages[0]['content']
    assert 'source_title' in messages[1]['content']
