import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { reviewBatch, saveBatchCleanup, uploadRetention, uploadReviewed } from '../scripts/batch-recovery.mjs';

const item = { date: '2026-01-02', dataType: 'fixture' };
const status = { ...item, importStatus: '1' };
const noPost = () => assert.fail('must not resubmit');
const hooks = {
  sources: {}, checkpoint() {}, log() {},
  post: async () => ({ items: [item] }),
  fetchStatus: async () => [status],
};

async function fixture(t, n = 1) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'upload-test-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const paths = [];
  for (let i = 0; i < n; i++) {
    const file = path.join(directory, 'sample,20260102-' + i + '.csv');
    await fs.writeFile(file, 'dummy-' + i);
    paths.push(file);
  }
  const options = { directory, paths, scope: ['test', 'unit'] };
  return { ...options, inspect: (args = {}) => reviewBatch({ ...options, ...args }) };
}

test('local review and stale confirmation stop before any browser launch', async t => {
  const { directory, paths } = await fixture(t);
  const script = fileURLToPath(new URL('../scripts/upload-private-data.mjs', import.meta.url));
  const codeRoot = fileURLToPath(new URL('../../../..', import.meta.url));
  const config = path.join(directory, 'offline.json');
  await fs.writeFile(config, JSON.stringify({ baseUrl: 'http://127.0.0.1:1' }));
  const run = (...args) => spawnSync(process.execPath,
    [script, '--batch', '--config', config, '--unit', '海风', '--file', paths[0], ...args],
    { encoding: 'utf8', timeout: 30000,
      env: { ...process.env, TOOLBOX_CODE_ROOT: codeRoot, TOOLBOX_DATA_ROOT: directory } });
  const result = run('--review-only');
  assert.equal(result.status, 0, result.stderr);
  const { token, count } = JSON.parse(result.stdout);
  assert.equal(count, 1);
  assert.match(token, /^[a-f0-9]{64}$/);
  await fs.writeFile(paths[0], 'changed');
  assert.notEqual(JSON.parse(run('--review-only').stdout).token, token);
  assert.equal(run('--batch-review', token).status, 3);
  const lockDir = path.join(directory, 'modules', 'upload', 'private_batch_upload', '.batch-upload');
  assert.deepEqual((await fs.readdir(lockDir)).filter(name => name.endsWith('.lock')), []);
  assert.notEqual(run('--no-verify').status, 0);
});

test('retention drops old receipts while preserving outstanding submissions and explicit reconfirmation', async t => {
  const { inspect, paths, directory } = await fixture(t, 2);
  const plan = await inspect();
  const [current, old] = plan.files;
  const now = Date.now();
  const updated = now - 10 * 86_400_000;
  const id = digit => digit.repeat(64);
  const verified = { state: 'verified', hash: old.hash, updated, batch: 'batch-1',
    dates: [item.date], expected: [id('c')] };
  plan.ledger.files[old.key] = verified;
  plan.ledger.files[id('1')] = { ...verified, batch: 'outstanding' };
  plan.ledger.files[id('2')] = { ...verified, state: 'accepted', batch: 'outstanding' };
  plan.ledger.files[id('3')] = { ...verified, state: 'pending' };
  plan.ledger.files[id('4')] = { ...verified, state: 'rejected' };
  plan.ledger.files[id('5')] = { ...verified, updated: undefined };
  await fs.writeFile(plan.filename, JSON.stringify(plan.ledger));
  const selected = await inspect({ paths: [paths[1]], retentionDays: 1, now });
  assert.deepEqual(selected.review.previous, [1]);
  assert.deepEqual(selected.review.expired, []);
  assert.equal(selected.ledger.files[old.key].state, 'verified');
  const cleanup = await inspect({ paths: [current.path], retentionDays: 1, now });
  assert.equal(JSON.parse(await fs.readFile(plan.filename)).files[old.key].state, 'verified');
  assert.equal(await saveBatchCleanup(cleanup), 2);
  const stored = JSON.parse(await fs.readFile(plan.filename)).files;
  assert.deepEqual(stored[old.key], { state: 'expired' });
  assert.equal(stored[id('1')].state, 'verified');
  assert.equal(stored[id('2')].state, 'accepted');
  assert.equal(stored[id('3')].state, 'pending');
  assert.equal(stored[id('4')], undefined);
  assert.equal(stored[id('5')].state, 'verified');
  const reuse = await inspect({ paths: [paths[1]], retentionDays: 1, now });
  assert.deepEqual(reuse.review.expired, [1]);
  assert.deepEqual(reuse.review.previous, [1]);
  assert.deepEqual(reuse.review.changed, []);
  const subdir = path.join(directory, 'batch-upload');
  assert.equal(await uploadRetention(subdir), 365);
  await fs.writeFile(path.join(directory, 'task-retention.json'), '{"upload_days":25}');
  assert.equal(await uploadRetention(subdir), null);
  await fs.writeFile(path.join(directory, 'task-retention.json'),
    '{"history_days":180,"success_log_days":7,"failure_log_days":30,"upload_days":25}');
  assert.equal(await uploadRetention(subdir), 25);
});

test('mandatory final readback, then recheck before skipping; ledger stores no paths or raw types', async t => {
  const { inspect } = await fixture(t);
  const plan = await inspect();
  let reads = 0;
  const fetchStatus = async dates => {
    assert.deepEqual(dates, [item.date]);
    reads++;
    return [status];
  };
  await uploadReviewed(plan, { ...hooks, fetchStatus });
  const again = await inspect();
  assert.deepEqual(again.review.previous, [1]);
  assert.notEqual(plan.review.token, again.review.token);
  await uploadReviewed(again, { ...hooks, fetchStatus, post: noPost });
  assert.equal(reads, 2);
  assert.doesNotMatch(await fs.readFile(plan.filename, 'utf8'), /sample|dummy|fixture/);
  assert.deepEqual((await inspect({ scope: ['other'] })).review.previous, []);
});

test('lost response leaves pre-written checkpoint, next attempt sends only untouched files', async t => {
  const { inspect } = await fixture(t, 13);
  const order = [];
  await assert.rejects(uploadReviewed(await inspect(), {
    ...hooks,
    post: async payload => {
      assert.equal(payload.length, 12);
      const disk = await inspect();
      assert.equal(Object.values(disk.ledger.files).filter(f => f.state === 'pending').length, 12);
      throw new Error('offline');
    },
  }), /offline/);
  await assert.rejects(uploadReviewed(await inspect(), {
    ...hooks,
    fetchStatus: async () => { order.push('check'); return [status]; },
    post: async payload => { order.push(payload[0].buffer.toString()); return { items: [item] }; },
  }), /无法确认/);
  assert.deepEqual(order, ['check', 'dummy-12', 'check']);
});

test('interrupted after receipt, readback outage pauses all work, then recovery without another post', async t => {
  const { inspect } = await fixture(t);
  const outage = { ...hooks, fetchStatus: async () => undefined };
  await assert.rejects(uploadReviewed(await inspect(), outage), /暂停/);
  await assert.rejects(uploadReviewed(await inspect(), { ...outage, post: noPost }), /暂停/);
  await uploadReviewed(await inspect(), { ...hooks, post: noPost });
});

test('empty, incomplete, mixed and non-unique receipts never count as success', async t => {
  const { inspect } = await fixture(t, 2);
  for (const [i, items] of [[], [item], [item, { ...item, detail: 'bad' }], [item, item], [{}, {}]].entries()) {
    const options = { scope: [i] };
    await assert.rejects(uploadReviewed(await inspect(options), { ...hooks, post: async () => ({ items }) }), /无法确认/);
    await assert.rejects(uploadReviewed(await inspect(options), { ...hooks, post: noPost }), /无法确认/);
  }
});

test('all batches share a single final lookup with no dependency on row order', async t => {
  const { inspect } = await fixture(t, 13);
  const items = Array.from({ length: 13 }, (_, i) => ({ ...item, dataType: 'row-' + i }));
  let index = 0;
  let reads = 0;
  await uploadReviewed(await inspect(), { ...hooks,
    post: async payload => ({ items: payload.map(() => items[index++]) }),
    fetchStatus: async () => {
      reads++;
      return items.map(row => ({ ...row, importStatus: 1 })).reverse();
    },
  });
  assert.equal(index, 13);
  assert.equal(reads, 1);
});

test('one status row cannot verify two separate batches', async t => {
  const { inspect } = await fixture(t, 13);
  const items = Array.from({ length: 12 }, (_, i) => ({ ...item, dataType: 'row-' + i }));
  await assert.rejects(uploadReviewed(await inspect(), { ...hooks,
    post: async payload => ({ items: items.slice(0, payload.length) }),
    fetchStatus: async () => items.map(row => ({ ...row, importStatus: 1 })),
  }), error => error.batchExit === 5);
});

test('unrelated, ambiguous, wrong-source and unsuccessful rows cannot verify a receipt', async t => {
  const { inspect } = await fixture(t);
  const sources = { fixture: 'OTHER' };
  for (const rows of [[], [status], [{ ...status, personalDataSource: 1 }],
    [{ ...status, personalDataSource: 0, importStatus: 0 }],
    [{ ...status, personalDataSource: 0, date: '2026-01-03' }],
    [0, 0].map(personalDataSource => ({ ...status, personalDataSource }))]) {
    await assert.rejects(uploadReviewed(await inspect(), { ...hooks, sources, fetchStatus: async () => rows }), /无法确认/);
  }
  await uploadReviewed(await inspect(), { ...hooks, sources, post: noPost,
    fetchStatus: async () => [{ ...status, personalDataSource: 0 }] });
});

test('changed file is identified; mutation after preview blocks the exact bytes sent', async t => {
  const { inspect, paths } = await fixture(t);
  await uploadReviewed(await inspect(), hooks);
  await fs.writeFile(paths[0], 'new');
  const changed = await inspect();
  assert.deepEqual(changed.review.changed, [1]);
  await fs.writeFile(paths[0], 'other');
  await assert.rejects(uploadReviewed(changed, { ...hooks, post: noPost }), /变化/);
  await uploadReviewed(await inspect(), hooks);
});

test('invalid and duplicate inputs are skipped, malformed progress never silently resets', async t => {
  const { inspect, paths } = await fixture(t);
  const plan = await inspect({ paths: [...paths, ...paths, paths[0] + '.txt'] });
  assert.deepEqual(plan.review.invalid, [2, 3]);
  await assert.rejects(uploadReviewed(plan, hooks), e => e.batchExit === 2);
  await fs.writeFile(plan.filename, '{}');
  await assert.rejects(inspect(), /格式异常/);
});

test('explicit rejection is retryable only on a subsequent reviewed run', async t => {
  const { inspect } = await fixture(t);
  await assert.rejects(uploadReviewed(await inspect(), {
    ...hooks, post: async () => ({ items: [{ ...item, detail: 'invalid input' }] }),
  }), error => error.batchExit === 2);
  const next = await inspect();
  assert.deepEqual(next.review.previous, [1]);
  await uploadReviewed(next, hooks);
});

test('no date or response identity leaves a changed file blocked even on a later run', async t => {
  const { inspect, directory } = await fixture(t);
  const file = path.join(directory, 'nodate.csv');
  const options = { paths: [file] };
  await fs.writeFile(file, 'one');
  const fetchStatus = () => assert.fail('cannot invent a query date');
  await assert.rejects(uploadReviewed(await inspect(options), {
    ...hooks, fetchStatus, post: async () => ({ items: [] }),
  }), error => error.batchExit === 5);
  await fs.writeFile(file, 'two');
  const next = await inspect(options);
  assert.deepEqual(next.review.changed, [1]);
  await assert.rejects(uploadReviewed(next, { ...hooks, fetchStatus, post: noPost }), /无法确认/);
});
