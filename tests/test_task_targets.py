import os
import pytest

from agent_tools.task_targets import normalize_targets, target_coverage


@pytest.mark.parametrize('value', [None, 'dist', [''], ['.'], ['../dist'], ['a/../dist'], ['/dist'],
    ['C:dist'], ['\\\\server\\dist'], ['dist:stream'], [' dist'], ['dist '], ['a/ dist'], ['a\x00b'],
    ['x'*513], ['dist']*11, ['dist','./dist/']])
def test_invalid_or_ambiguous_target_list_is_rejected(value):
    with pytest.raises(ValueError): normalize_targets(value)


def test_relative_paths_are_canonical_without_resolving_files():
    assert normalize_targets(['./frontend\\node_modules/', '.pytest_cache']) == ['frontend/node_modules','.pytest_cache']


def test_only_complete_returned_facts_satisfy_each_explicit_target():
    verified = {'candidates': [{'relative_path':'dist','size_exact':True,'eligible':False},
                               {'relative_path':'target','size_exact':False,'eligible':False}]}
    result = target_coverage(['dist','target','not-seen'],verified)
    assert result['status']=='INCOMPLETE' and result['complete_count']==1
    assert [row['status'] for row in result['targets']]==['COMPLETE','PARTIAL','NOT_REPORTED']
    assert target_coverage(['dist'],verified)['status']=='SATISFIED'  # Eligibility is a separate decision.
    assert target_coverage(['dist'])['status']=='UNVERIFIED'
    assert target_coverage([])['status']=='NOT_REQUESTED'


@pytest.mark.skipif(os.name!='nt',reason='Windows name comparison')
def test_windows_target_comparison_and_duplicates_use_native_case_rules():
    assert target_coverage(['Frontend\\dist'],{'candidates':[{'relative_path':'frontend/dist','size_exact':True}]})['status']=='SATISFIED'
    with pytest.raises(ValueError): normalize_targets(['dist','DIST'])
