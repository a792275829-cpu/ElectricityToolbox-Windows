// All mutations run under the batch auth lock. The read-only preview needs no lock:
// the worker rechecks both the ledger revision and every file after taking the lock.
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { MAX_BYTES, isAllowedFile, planBatches, sourceName } from './batch-plan.mjs';
import { writePrivateJson } from './qingneng-account.mjs';

const hash = value => crypto.createHash('sha256').update(value).digest('hex');
const digest = value => hash(JSON.stringify(value));
const isDigest = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
export function batchError(message, exitCode) {
  return Object.assign(new Error(message), { batchExit: exitCode });
}
const day = value => {
  const date = typeof value === 'string' ? value.slice(0, 10) : '';
  return /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(date))
    && new Date(date).toISOString().startsWith(date) ? date : '';
};

async function readLedger(filename) {
  let data;
  try {
    for (const directory of [path.dirname(path.dirname(filename)), path.dirname(filename)]) {
      const info = await fs.lstat(directory);
      if (!info.isDirectory() || info.isSymbolicLink()) throw new Error('invalid directory');
    }
    const info = await fs.lstat(filename);
    if (!info.isFile() || info.nlink !== 1) throw new Error('invalid file');
    data = JSON.parse(await fs.readFile(filename, 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') return { version: 1, files: {} };
    throw new Error('无法读取上传进度，已停止提交。');
  }
  const valid = data?.version === 1 && data.files && typeof data.files === 'object'
    && !Array.isArray(data.files) && Object.entries(data.files).every(([key, entry]) => {
      if (!isDigest(key)) return false;
      if (entry?.state === 'expired') return Object.keys(entry).length === 1;
      return isDigest(entry?.hash)
        && ['planned', 'pending', 'accepted', 'verified', 'rejected'].includes(entry.state)
        && Array.isArray(entry.dates) && entry.dates.every(d => day(d) === d && d)
        && Array.isArray(entry.expected) && entry.expected.every(isDigest)
        && (!['accepted', 'verified'].includes(entry.state)
          || (typeof entry.batch === 'string' && entry.batch && entry.expected.length && entry.dates.length));
    });
  if (!valid) throw new Error('上传进度格式异常，已停止提交。');
  return data;
}

function expire(ledger, selected, days, now) {
  if (!Number.isInteger(days) || days < 1 || days > 36500) return 0;
  const cutoff = now - days * 86_400_000;
  const outstanding = new Set(Object.values(ledger.files)
    .filter(entry => entry.state === 'accepted').map(entry => entry.batch));
  let removed = 0;
  for (const [key, entry] of Object.entries(ledger.files)) {
    if (selected.has(key) || !Number.isSafeInteger(entry.updated) || entry.updated <= 0
        || entry.updated >= cutoff) continue;
    if (entry.state === 'verified' && !outstanding.has(entry.batch)) {
      // Keep a path digest so reuse still requires confirmation after the receipt expires.
      ledger.files[key] = { state: 'expired' };
    } else if (entry.state === 'planned' || entry.state === 'rejected') {
      delete ledger.files[key];
    } else {
      continue;
    }
    removed++;
  }
  return removed;
}

export async function uploadRetention(directory) {
  try {
    const filename = path.join(path.dirname(directory), 'task-retention.json');
    const stat = await fs.lstat(filename);
    if (!stat.isFile()) return null;
    const value = JSON.parse(await fs.readFile(filename, 'utf8'));
    const fields = ['history_days', 'success_log_days', 'failure_log_days', 'upload_days'];
    if (!value || Object.keys(value).length !== fields.length || !fields.every(key =>
      Number.isInteger(value[key]) && value[key] >= 1 && value[key] <= 36500)
      || value.history_days < Math.max(value.success_log_days, value.failure_log_days)) return null;
    return value.upload_days;
  } catch (error) {
    return error.code === 'ENOENT' ? 365 : null;
  }
}

export async function reviewBatch({ directory, scope, paths, date, retentionDays = 365, now = Date.now() }) {
  const filename = path.join(directory, digest(scope) + '.json');
  const ledger = await readLedger(filename);
  const files = [];
  const seen = new Set();
  const invalid = [];
  const changed = [];
  const previous = [];
  const expired = [];
  for (const [index, value] of paths.entries()) {
    const resolved = path.resolve(value);
    const key = hash(resolved.toLowerCase());
    const stat = await fs.stat(resolved).catch(() => null);
    if (seen.has(key) || !isAllowedFile(path.basename(resolved)) || !stat?.isFile()
        || !stat.size || stat.size > MAX_BYTES) {
      invalid.push(index + 1);
      continue;
    }
    const buffer = await fs.readFile(resolved).catch(() => null);
    if (!buffer?.length || buffer.length > MAX_BYTES) {
      invalid.push(index + 1);
      continue;
    }
    seen.add(key);
    const fingerprint = hash(buffer);
    const old = ledger.files[key];
    if (old) {
      previous.push(index + 1);
      if (old.state === 'expired') expired.push(index + 1);
      else if (old.hash !== fingerprint) changed.push(index + 1);
    }
    const hint = path.basename(resolved).replace(/^.*?(20\d{2})(\d{2})(\d{2}).*$/, '$1-$2-$3');
    files.push({ key, path: resolved, index: index + 1, hash: fingerprint,
      size: buffer.length, date: day(date) || day(hint) });
  }
  if (!files.length) throw batchError('没有可上传的文件，请检查类型、大小和文件是否存在。', 2);
  // Bind confirmation to the on-disk ledger, including records eligible for cleanup.
  const token = digest([scope, ledger, files.map(f => [f.key, f.hash, f.index, f.date]), invalid]);
  const pruned = expire(ledger, seen, retentionDays, now);
  return { filename, ledger, files, pruned, review: { token, invalid, changed, previous, expired, count: files.length } };
}

export async function saveBatchCleanup(plan) {
  if (plan.pruned) await writePrivateJson(plan.filename, plan.ledger);
  return plan.pruned;
}

function matchKey(row, sources) {
  const date = day(row?.date);
  const type = row?.dataType;
  if (!date || typeof type !== 'string' || !type.trim()) return null;
  const source = Object.hasOwn(sources, type) ? sourceName(sources[type]) : '';
  return { date, key: digest([date, type, source]), source };
}

// There is no documented mapping of response order to filename. A complete,
// all-success receipt can be verified as a group. Never assign a partial receipt
// to individual files by guessing the order.
function receipt(items, batch, sources) {
  const keys = items.map(row => matchKey(row, sources));
  const dates = [...new Set([...keys.map(k => k?.date), ...batch.files.map(f => f.date)].filter(Boolean))];
  const complete = items.length === batch.files.length;
  const expected = keys.filter(Boolean).map(k => k.key);
  if (complete && items.every(row => row.detail)) return { state: 'rejected', dates, expected: [] };
  if (complete && items.every(row => !row.detail) && new Set(expected).size === items.length) {
    return { state: 'accepted', batch: crypto.randomUUID(), dates: [...new Set(keys.map(k => k.date))], expected };
  }
  return { state: 'pending', dates, expected: [] };
}

async function verify(entries, sources, fetchStatus) {
  const dates = [...new Set(entries.flatMap(entry => entry.dates))].sort();
  if (!dates.length) return;
  const rows = await fetchStatus(dates);
  if (!Array.isArray(rows)) throw batchError('状态回读不可用，上传已暂停。请恢复连接或登录后重新核验。', 4);
  const status = new Map();
  for (const row of rows) {
    const match = matchKey(row, sources);
    if (!match || (match.source && sourceName(row.personalDataSource) !== match.source)) continue;
    status.set(match.key, !status.has(match.key) && String(row.importStatus) === '1');
  }
  // A single status row cannot prove two separate multipart submissions.
  const owners = new Map();
  for (const entry of entries) {
    for (const key of entry.expected) {
      if (owners.has(key) && owners.get(key) !== entry.batch) status.set(key, false);
      owners.set(key, entry.batch);
    }
  }
  for (const entry of entries) {
    if (entry.state === 'accepted' || entry.state === 'verified') {
      const state = entry.expected.every(key => status.get(key)) ? 'verified' : 'accepted';
      if (state !== entry.state) entry.updated = Date.now();
      entry.state = state;
    }
  }
}

export async function uploadReviewed(plan, { sources, post, fetchStatus, checkpoint, log }) {
  const { ledger, files, filename, review } = plan;
  const save = () => writePrivateJson(filename, ledger);
  const records = ledger.files;
  const previous = files.map(f => records[f.key]).filter(entry =>
    entry && ['pending', 'accepted', 'verified'].includes(entry.state));
  if (previous.length) {
    log('正在核验上次的提交记录…');
    await verify(previous, sources, fetchStatus);
    await save();
  }
  const remaining = files.filter(file => {
    const old = records[file.key];
    return !old || ['planned', 'rejected', 'expired'].includes(old.state)
      || (old.state === 'verified' && old.hash !== file.hash);
  });
  const mark = (batch, result) => {
    for (const file of batch.files) {
      records[file.key] = { ...result, hash: file.hash, updated: Date.now() };
    }
  };
  mark({ files: remaining }, { state: 'planned', dates: [], expected: [] });
  await save();
  const batches = planBatches(remaining);
  const submitted = [];
  try {
    for (const [i, batch] of batches.entries()) {
      checkpoint();
      const payload = [];
      for (const file of batch.files) {
        const buffer = await fs.readFile(file.path).catch(() => null);
        if (!buffer || hash(buffer) !== file.hash) throw batchError('文件在确认后发生变化，请重新选择并确认。', 3);
        payload.push({ path: file.path, buffer });
      }
      checkpoint();
      log('正在提交第 ' + (i + 1) + '/' + batches.length + ' 批，共 ' + payload.length + ' 个文件。');
      mark(batch, receipt([], batch, sources));
      await save(); // A crash anywhere after this point must never cause a blind retry.
      submitted.push(...batch.files);
      const { items } = await post(payload);
      mark(batch, receipt(items, batch, sources));
      await save();
    }
  } finally {
    if (submitted.length) {
      await verify(submitted.map(f => records[f.key]), sources, fetchStatus);
      await save();
    }
  }
  const byState = state => files.filter(f => records[f.key].state === state);
  const verified = byState('verified').length;
  const rejected = byState('rejected');
  const pending = [...byState('pending'), ...byState('accepted')];
  log('已核验 ' + verified + ' 个，本次提交 ' + submitted.length + ' 个，跳过无效或重复项 ' + review.invalid.length + ' 个。');
  if (rejected.length) log('导入失败的文件序号：' + rejected.map(f => f.index).join('、'));
  if (pending.length) {
    log('待核验的文件序号：' + pending.map(f => f.index).join('、'));
    throw batchError('部分提交无法确认，请核对网站。再次选择时将先核验，不会自动重传。', 5);
  }
  if (rejected.length || review.invalid.length) {
    throw batchError('部分文件无效或导入失败，请修正后重新选择。', 2);
  }
}
