import assert from 'node:assert/strict';
import { test } from 'node:test';
import { matchesRenewalScope, normalizeRenewalScope } from '../src/services/scoring/dominance.ts';

test('已集齐套装范围只收已集齐套装里的四星、五星部件', () => {
  assert.equal(matchesRenewalScope(5, true, 'complete_suits', true), true);
  assert.equal(matchesRenewalScope(4, true, 'complete_suits', true), true);
  assert.equal(matchesRenewalScope(5, true, 'complete_suits', false), false);
  assert.equal(matchesRenewalScope(5, false, 'complete_suits', false), false);
  assert.equal(matchesRenewalScope(3, true, 'complete_suits', true), false);
});

test('其他范围不受套装是否集齐影响', () => {
  assert.equal(matchesRenewalScope(5, false, 'five_plus_four_suits'), true);
  assert.equal(matchesRenewalScope(4, true, 'five_plus_four_suits', false), true);
  assert.equal(matchesRenewalScope(4, false, 'five_plus_four_suits', true), false);
});

test('保存的新范围能被读回', () => {
  assert.equal(normalizeRenewalScope('complete_suits'), 'complete_suits');
  assert.equal(normalizeRenewalScope('bogus'), 'all');
});
