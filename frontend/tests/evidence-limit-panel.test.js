import test from 'node:test';
import assert from 'node:assert/strict';
import { panel } from './panel-setup-harness.js';

test('an evidence-limited receipt is handled, cannot execute, and is not labeled as changed files', () => {
  const state=panel({request:()=>{throw new Error('No request expected');}});
  state.plan.value={id:'limited-plan',status:'COMPLETED_WITH_ISSUES',items:[{status:'RETAINED_LIMIT'}]};
  assert.equal(state.handled.value,1);
  assert.equal(state.canExecute.value,false);
  assert.match(state.statusNames.RETAINED_LIMIT,/超限.*保留/);
  assert.doesNotMatch(state.statusNames.RETAINED_LIMIT,/变化/);
});

test('single-file evidence cap does not submit another unchanged refinement', async () => {
  const state=panel({request:()=>{throw new Error('No request expected');}});
  state.scan.value={id:'scan',root:'D:/artificial',candidates:[]};
  await state.inspectMore({candidate_id:'limited',size_exact:false,scan_detail:{reason:'EVIDENCE_FILE_LIMIT'}});
  assert.equal(state.calls.length,0);
});
