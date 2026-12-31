import { chromium } from 'playwright';
import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { loadSharedAccount, markAccountSession, prepareAccountSession, writePrivateJson } from './qingneng-account.mjs';
import { dataPath } from './storage-paths.mjs';
import { acquireAuthLock } from './auth-lock.mjs';
import { batchError, reviewBatch, saveBatchCleanup, uploadRetention, uploadReviewed } from './batch-recovery.mjs';
import {
  TARGETS,
  buildMultipart,
  buildSourceMap,
  parseFileArguments,
  resolveTarget,
  sourceName,
  parseImportResponse,
} from './batch-plan.mjs';


const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');
const dataDir = dataPath(rootDir);
const defaultConfigPath = path.join(dataDir, 'upload.config.json');

const targets = TARGETS;

function redact(message) {
  // 登录接口把用户名/加密密码放在 URL query，Playwright 的错误栈常带完整 URL；
  // 命令行直跑没有 Python 侧 toolbox_redaction 包装，这里做等价的兜底脱敏。
  return String(message ?? '')
    .replace(/(https?:\/\/[^\s<>"']+)\?[^\s<>"']*/g, '$1?[参数已隐藏]')
    .replace(/(["']?(?:password|passwd|username|access_token|refresh_token|token|secret|密码|账号)["']?\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&}\n]+)/gi, '$1[已隐藏]')
    .replace(/(--(?:password|username|token|secret)\s+)(?:"[^"]*"|'[^']*'|\S+)/gi, '$1[已隐藏]')
    .replace(/((?:authorization|cookie|set-cookie)\s*[:=]\s*)[^\n]+/gi, '$1[已隐藏]');
}

function log(message = '') {
  console.log(redact(message));
}

function safeErrorMessage(error) {
  return redact(String(error?.message || error || '未知错误')).split('\nCall log:')[0].trim();
}

function loginFailure(kind, message) {
  const error = new Error(message);
  error.login_kind = kind;
  return error;
}

function parseArgs(argv) {
  const args = {
    mode: 'plan',
    source: undefined,
    configPath: undefined,
    headless: undefined,
    batchState: false,
    unit: undefined,
    files: [],
    summaryType: undefined,
    reviewOnly: false,
    date: undefined,
    powerSource: undefined,
  };

  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--plan') args.mode = 'plan';
    else if (arg === '--execute') args.mode = 'execute';
    else if (arg === '--login') args.mode = 'login';
    else if (arg === '--batch') {
      // 批量模式使用独立的登录态与浏览器目录，可与“出清结果汇总上传”同时运行。
      args.batchState = true;
      if (args.mode === 'plan') args.mode = 'batch';
    }
    else if (arg === '--status') {
      args.mode = 'status';
      args.batchState = true;
    }
    else if (arg === '--date') args.date = argv[++i];
    else if (arg === '--headed') args.headless = false;
    else if (arg === '--headless') args.headless = true;
    else if (arg === '--source') args.source = argv[++i];
    else if (arg === '--review-manifest') args.reviewManifest = argv[++i];
    else if (arg === '--config') {
      args.configPath = argv[++i];
      if (!args.configPath || args.configPath.startsWith('--')) throw new Error('--config 需要配置文件路径。');
    }
    else if (arg === '--unit') args.unit = argv[++i];
    else if (arg === '--file') args.files.push(String(argv[++i] ?? ''));
    else if (arg === '--files') {
      // 兼容 --files a,b,c 逗号拆分与 GUI 逐个文件重复传参；
      // Windows 路径本身可以含逗号，含逗号的整体路径保护由 parseFileArguments 完成。
      args.files.push(...parseFileArguments([String(argv[++i] ?? '')]));
    }
    else if (arg === '--summary-type') args.summaryType = argv[++i];
    else if (arg === '--power-source') args.powerSource = argv[++i];
    else if (arg === '--review-only') args.reviewOnly = true;
    else if (arg === '--batch-review') {
      args.batchReview = argv[++i];
      if (!/^[a-f0-9]{64}$/.test(args.batchReview)) throw new Error('无效的上传确认标识。');
    }
    else if (arg === '--no-verify') throw new Error('批量上传必须回读，已停用 --no-verify。');
    else throw new Error(`未知参数：${arg}`);
  }

  return args;
}

async function readJson(filePath, fallback = undefined) {
  try {
    return JSON.parse(await fs.readFile(filePath, 'utf8'));
  } catch (error) {
    if (fallback !== undefined && error.code === 'ENOENT') return fallback;
    throw error;
  }
}

async function loadConfig(args) {
  let config;
  try {
    config = await readJson(args.configPath ?? defaultConfigPath);
  } catch (error) {
    if (args.configPath !== undefined || error.code !== 'ENOENT') throw error;
    config = await readJson(path.join(rootDir, 'upload.config.defaults.json'));
  }
  const loginConfigPath = dataPath(path.resolve(config.loginConfigPath ?? path.join(dataDir, 'config.json')));
  const loginConfig = await readJson(loginConfigPath, {});
  const sharedAccount = await loadSharedAccount(path.resolve(rootDir, '../..'));
  const sourceDir = args.source ?? config.sourceDir;
  if (args.mode !== 'login' && !args.batchState && !sourceDir) throw new Error('请选择复盘文件夹或配置 sourceDir。');
  // 批量上传与目录上传是两条可并行的路径：登录态、锁和浏览器目录各自独立。
  const stateDir = args.batchState ? path.join(dataDir, '.batch-upload') : dataDir;

  return {
    ...config,
    loginConfigPath,
    username: sharedAccount.username ?? loginConfig.username,
    password: sharedAccount.password ?? loginConfig.password,
    accountRevision: sharedAccount.revision ?? '',
    headless: args.headless ?? config.headless ?? loginConfig.headless ?? true,
    sourceDir: path.resolve(sourceDir ?? dataDir),
    authStatePath: dataPath(path.resolve(
      args.batchState ? path.join(stateDir, 'auth_state.json') : (config.authStatePath ?? path.join(stateDir, 'auth_state.json')),
    )),
    userDataDir: dataPath(path.resolve(
      args.batchState ? path.join(stateDir, '.browser-profile') : (config.userDataDir ?? path.join(stateDir, '.browser-profile-uploader')),
    )),

    chromeExecutablePath: config.chromeExecutablePath,
    baseUrl: config.baseUrl ?? 'https://xhxt.chng.com.cn',
  };
}

async function pathExists(filePath) {
  try {
    await fs.access(filePath);
    return true;
  } catch {
    return false;
  }
}

const LEGACY_PROFILE_NAMES = new Set(['.browser-profile', '.browser-profile-uploader']);

async function findWindowsSystemBrowser() {
  const roots = ['PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA']
    .map((key) => process.env[key])
    .filter(Boolean);
  for (const relative of [
    path.join('Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join('Google', 'Chrome', 'Application', 'chrome.exe'),
  ]) {
    for (const root of roots) {
      const candidate = path.join(root, relative);
      if (await pathExists(candidate)) return candidate;
    }
  }
  return undefined;
}

async function cleanupLegacyProfileDir(config) {
  try {
    const stateStat = await fs.stat(config.authStatePath);
    if (!stateStat.isFile() || stateStat.size <= 0) return;
    const target = path.resolve(config.userDataDir);
    if (!LEGACY_PROFILE_NAMES.has(path.basename(target))) return;
    if (path.dirname(target) !== path.dirname(path.resolve(config.authStatePath))) return;
    const stat = await fs.lstat(target);
    if (stat.isSymbolicLink() || !stat.isDirectory()) return;
    await fs.rm(target, { recursive: true, force: true });
    log(`已清理旧浏览器缓存目录：${path.basename(target)}`);
  } catch {
    // Best-effort cleanup; never block upload or login flows.
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// 登录态锁由 ./auth-lock.mjs 提供（stale-lock reaper / inode 校验 / 0o600）。

function isExcelFile(name) {
  const lower = name.toLowerCase();
  return !name.startsWith('~$') && (lower.endsWith('.xlsx') || lower.endsWith('.xls'));
}

async function collectPlan(sourceDir) {
  const entries = await fs.readdir(sourceDir, { withFileTypes: true });
  const dirs = entries.filter((entry) => entry.isDirectory());
  const entriesByDirectory = new Map();
  const plan = [];

  for (const target of targets) {
    checkpoint();
    const matchedDirs = dirs.filter((dir) => target.aliases.some((alias) => dir.name.includes(alias)));
    const files = [];

    for (const dir of matchedDirs) {
      const unitDir = path.join(sourceDir, dir.name);
      if (!entriesByDirectory.has(unitDir)) {
        entriesByDirectory.set(unitDir, await fs.readdir(unitDir, { withFileTypes: true }));
      }
      const unitEntries = entriesByDirectory.get(unitDir);
      for (const entry of unitEntries) {
        if (entry.isFile() && isExcelFile(entry.name) && !entry.name.includes('节点电价查询')) {
          files.push(path.join(unitDir, entry.name));
        }
      }
    }

    files.sort((a, b) => a.localeCompare(b, 'zh-CN'));
    if (files.length > 0) {
      plan.push({ target, files, duplicates: findDuplicateKinds(files) });
    }
  }

  return plan;
}

async function collectReviewedPlan(sourceDir, filename) {
  const grouped = new Map();
  const seen = new Set();
  for (const [station, relative] of await readJson(filename)) {
    const target = resolveTarget(station);
    const file = path.resolve(sourceDir, relative);
    const member = path.relative(sourceDir, file);
    if (!member || path.isAbsolute(member) || member.split(path.sep)[0] === '..'
        || !isExcelFile(path.basename(file)) || seen.has(file)
        || !(await fs.lstat(file)).isFile()) {
      throw new Error('核对过的文件清单已变化，请重新预览。');
    }
    seen.add(file);
    if (!grouped.has(target.key)) grouped.set(target.key, { target, files: [] });
    grouped.get(target.key).files.push(file);
  }
  return [...grouped.values()].map(({ target, files }) => ({ target, files, duplicates: findDuplicateKinds(files) }));
}

function fileKind(filePath) {
  const name = path.basename(filePath);
  if (name.includes('日前')) return '日前';
  if (name.includes('实时')) return '实时';
  if (name.includes('日清')) return '日清';
  if (name.includes('月度')) return '月度';
  return undefined;
}

function findDuplicateKinds(files) {
  const counts = new Map();
  for (const file of files) {
    const kind = fileKind(file);
    if (kind) counts.set(kind, (counts.get(kind) ?? 0) + 1);
  }
  return [...counts.entries()].filter(([, count]) => count > 1).map(([kind]) => kind);
}

function printPlan(plan) {
  if (plan.length === 0) {
    log('未找到可上传文件。请确认选择的文件夹下有海风、鮀莲、归湖、东莞、汕头、海门等子文件夹。');
    return;
  }

  log('上传计划:');
  for (const item of plan) {
    log(`- ${item.target.key} -> ${item.target.company}`);
    for (const file of item.files) log(`  ${file}`);
    if (item.duplicates.length > 0) {
      log(`  警告: 存在同类重复文件，后上传的可能覆盖前一次: ${item.duplicates.join('、')}`);
    }
  }
}

async function launchContext(config) {
  log(`启动浏览器：${config.headless ? '后台模式' : '可见模式'}`);
  const launchOptions = {
    headless: config.headless,
  };
  const proxyServer = process.env.HTTPS_PROXY || process.env.HTTP_PROXY || process.env.ALL_PROXY
    || process.env.https_proxy || process.env.http_proxy || process.env.all_proxy;
  if (proxyServer) {
    const bypass = ['localhost', '127.0.0.1', '::1'];
    const rawNoProxy = process.env.NO_PROXY || process.env.no_proxy || '';
    for (const entry of rawNoProxy.split(',')) {
      const trimmed = entry.trim();
      if (trimmed && !bypass.includes(trimmed)) bypass.push(trimmed);
    }
    launchOptions.proxy = { server: proxyServer, bypass: bypass.join(',') };
  }
  if (config.chromeExecutablePath && await pathExists(config.chromeExecutablePath)) {
    launchOptions.executablePath = config.chromeExecutablePath;
  } else if (!config.headless) {
    const systemBrowser = await findWindowsSystemBrowser();
    if (!systemBrowser) {
      throw new Error('未找到可用的系统浏览器（Microsoft Edge 或 Google Chrome）。可见登录窗口需要本机已安装 Edge 或 Chrome，请先安装后重试。');
    }
    launchOptions.executablePath = systemBrowser;
  }

  const browser = await chromium.launch(launchOptions);
  let context;
  try {
    context = await browser.newContext({
      viewport: { width: 1600, height: 950 },
      acceptDownloads: true,
    });
    await prepareAccountSession(context, config);
    if (!context.qingnengAccountChanged && await pathExists(config.authStatePath)) {
      try {
        const state = await readJson(config.authStatePath);
        if (Array.isArray(state?.cookies) && state.cookies.length > 0) {
          await context.addCookies(state.cookies);
        }
      } catch (error) {
        log(`读取私有上传登录态失败，将重新登录：${error.message}`);
      }
    }
  } catch (error) {
    await context?.close().catch(() => {});
    await browser.close().catch(() => {});
    throw error;
  }
  log('浏览器启动完成。');
  return { browser, context };
}

async function saveAuthState(context, config) {
  await writePrivateJson(config.authStatePath, await context.storageState());
  await markAccountSession(context, config);
  await cleanupLegacyProfileDir(config);
}

async function readTenantSession(context, config) {
  const response = await context.request.get(`${config.baseUrl}/usercenter/web/pf/tenant/user/info`, {
    timeout: 20_000,
  }).catch(() => undefined);
  if (response?.status() !== 200) return undefined;
  return response.json().catch(() => undefined);
}

async function isLoggedIn(context, config) {
  log('检查登录态...');
  const body = await readTenantSession(context, config);
  return body?.retCode === 'T200';
}

function encryptPassword(publicKeyBase64, password) {
  const publicKey = crypto.createPublicKey({
    key: Buffer.from(publicKeyBase64, 'base64'),
    format: 'der',
    type: 'spki',
  });
  return crypto.publicEncrypt({
    key: publicKey,
    padding: crypto.constants.RSA_PKCS1_PADDING,
  }, Buffer.from(password, 'utf8')).toString('base64');
}

async function apiLogin(context, config) {
  if (!config.username || !config.password) {
    throw loginFailure('credentials', 'config.json 缺少 username/password，无法自动登录。');
  }

  log('获取登录公钥...');
  let keyResponse;
  try {
    keyResponse = await context.request.get(`${config.baseUrl}/usercenter/web/pf/login/info/publicKey`, {
      timeout: 60_000,
    });
  } catch (error) {
    throw loginFailure('network', `获取登录公钥失败：${safeErrorMessage(error)}。请确认内网/VPN/代理可访问 ${config.baseUrl}`);
  }
  if (keyResponse.status() >= 400) {
    throw loginFailure('server', `获取登录公钥失败 HTTP ${keyResponse.status()}`);
  }
  const keyBody = await keyResponse.json();
  const publicKey = keyBody?.data;
  if (!publicKey) throw loginFailure('protocol', '登录公钥为空。');

  const encryptedPassword = encryptPassword(publicKey, config.password);
  log('提交登录请求...');
  const loginResponse = await context.request.post(`${config.baseUrl}/usercenter/web/login`, {
    params: {
      loginMode: 2,
      username: config.username,
      password: encryptedPassword,
    },
    timeout: 60_000,
  });
  const loginBody = await loginResponse.json().catch(() => undefined);
  if (loginResponse.status() !== 200 || loginBody?.retCode !== 'T200') {
    // 响应体可能含 token，只回报状态与业务返回码，不打印全文。
    const verification = /验证|滑块|短信|captcha/i.test(String(loginBody?.retMsg || ''));
    throw loginFailure(verification ? 'verification' : 'credentials',
      `自动登录失败 HTTP ${loginResponse.status()}（retCode=${loginBody?.retCode ?? 'unknown'}），请核对账号配置。`);
  }
}

async function ensureLogin(context, config) {
  if (!context.qingnengAccountChanged && await isLoggedIn(context, config)) {
    log('登录态有效。');
    return;
  }
  log('登录态失效，正在自动登录...');
  await apiLogin(context, config);
  if (!await isLoggedIn(context, config)) {
    throw loginFailure('session', '自动登录后仍未检测到有效登录态。');
  }
  await saveAuthState(context, config);
  log('自动登录成功。');
}

function isLoginPage(page) {
  return page.url().includes('/usercenter/#/login');
}

async function openTenantImportPage(page, config, target) {
  const switchResponse = await page.goto(`${config.baseUrl}/usercenter/web/switchTenant?tenantId=${target.tenantId}`, {
    waitUntil: 'domcontentloaded',
    timeout: 30_000,
  });
  if (!switchResponse?.ok() || isLoginPage(page)) {
    throw new Error(`单位切换未成功（HTTP ${switchResponse?.status() ?? 'unknown'}）。`);
  }
  const result = await switchResponse.json().catch(() => undefined);
  if (result?.retCode !== undefined && result.retCode !== 'T200') {
    throw new Error('单位切换接口返回失败。');
  }
  const importResponse = await page.goto(`${config.baseUrl}${target.pagePath}`, {
    waitUntil: 'domcontentloaded',
    timeout: 60_000,
  });
  if (!importResponse?.ok() || isLoginPage(page)) {
    throw new Error('无法进入目标单位的导入页面，请检查登录态。');
  }
  await page.waitForLoadState('networkidle', { timeout: 15_000 }).catch(() => {});
  const session = await readTenantSession(page.context(), config);
  if (session?.retCode !== 'T200' || session.data?.tenantId !== target.tenantId) {
    throw new Error('无法确认当前单位与目标单位一致，已停止导入。');
  }
}

async function switchTenant(page, config, target) {
  let lastError;

  for (let attempt = 1; attempt <= 3; attempt += 1) {
    log(`切换单位：${target.key} -> ${target.company}`);
    try {
      await openTenantImportPage(page, config, target);
    } catch (error) {
      lastError = error;
      if (attempt < 3) {
        log(`打开导入页面失败，正在重新检查登录态后重试（${attempt}/3）：${error.message}`);
        await ensureLogin(page.context(), config);
        await sleep(3000);
        continue;
      }
      break;
    }

    if (!isLoginPage(page)) {
      log('等待上传文件控件...');
      try {
        await page.locator('input[name="files"][type="file"], input[type="file"]').first().waitFor({
          state: 'attached',
          timeout: 45_000,
        });
        log('上传入口已就绪。');
        return;
      } catch (error) {
        lastError = error;
        if (attempt < 3) {
          log(`上传入口暂未就绪，重新检查登录态后重试（${attempt}/3）：${error.message}`);
          await ensureLogin(page.context(), config);
          await sleep(3000);
          continue;
        }
      }
    }

    if (attempt < 3 && isLoginPage(page)) {
      log('进入上传页面时发现登录态失效，正在自动重新登录并重试...');
      await ensureLogin(page.context(), config);
      continue;
    }

    break;
  }

  const debugDir = path.join(dataDir, 'logs', 'debug');
  await fs.mkdir(debugDir, { recursive: true }).catch(() => {});
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  const screenshotPath = path.join(debugDir, `${target.key}-${stamp}.png`);
  await page.screenshot({ path: screenshotPath, fullPage: true }).catch(() => {});
  const title = await page.title().catch(() => '');
  const bodyText = await page.locator('body').innerText({ timeout: 3000 }).catch(() => '');
  throw new Error([
    `等待上传文件控件超时：${target.key}`,
    `当前URL：${page.url()}`,
    `页面标题：${title}`,
    `截图：${screenshotPath}`,
    `页面文本片段：${bodyText.slice(0, 500)}`,
    `原始错误：${lastError?.message ?? '进入上传页面后被重定向到登录页'}`,
  ].join('\n'));
}

async function uploadFile(page, filePath, current, total) {
  log(`[${current}/${total}] 上传：${filePath}`);
  log('等待上传接口返回...');
  const startedAt = Date.now();
  const heartbeat = setInterval(() => {
    const elapsedSeconds = Math.round((Date.now() - startedAt) / 1000);
    log(`[${current}/${total}] 服务器仍在处理，已等待 ${elapsedSeconds} 秒：${path.basename(filePath)}`);
  }, 15_000);

  const responsePromise = page.waitForResponse((response) => (
    response.url().includes('/gdfire/api/data/personal/import') && response.request().method() === 'POST'
  ), { timeout: 120_000 });

  try {
    await page.locator('input[name="files"][type="file"], input[type="file"]').first().setInputFiles(filePath);
    const response = await responsePromise;
    const body = await response.json().catch(async () => ({ text: await response.text() }));
    if (response.status() >= 400) {
      throw new Error(`上传失败 HTTP ${response.status()}: ${JSON.stringify(body).slice(0, 500)}`);
    }
    const parsed = parseImportResponse(body);
    if (parsed.failed.length > 0) {
      const reasons = parsed.failed.map((item) => item.detail).join('；');
      throw new Error(`上传失败：${reasons}`);
    }
    if (parsed.succeeded.length === 0) {
      throw new Error(`上传未返回成功记录：${JSON.stringify(body).slice(0, 500)}`);
    }
  } finally {
    clearInterval(heartbeat);
  }
  log(`[${current}/${total}] 成功：${path.basename(filePath)}`);
}

class TaskCancelled extends Error {}

function checkpoint() {
  const marker = process.env.TOOLBOX_TASK_CANCEL_FILE;
  if (marker && existsSync(marker)) {
    throw new TaskCancelled('任务已取消，已完成的上传请查看日志。');
  }
}

async function executeUpload(plan, config) {
  const releaseLock = await acquireAuthLock(config, undefined, log, checkpoint);
  let browser;
  let context;
  try {
    ({ browser, context } = await launchContext(config));
    await ensureLogin(context, config);
    const page = await context.newPage();
    const totalFiles = plan.reduce((total, item) => total + item.files.length, 0);
    let currentFile = 0;
    log(`本次共需上传 ${totalFiles} 个文件。`);
    for (const item of plan) {
      checkpoint();
      await switchTenant(page, config, item.target);
      for (const file of item.files) {
        checkpoint();
        currentFile += 1;
        await uploadFile(page, file, currentFile, totalFiles);
      }
    }
    await saveAuthState(context, config);
  } finally {
    await context?.close().catch(() => {});
    await browser?.close().catch(() => {});
    await releaseLock();
  }
}

async function switchTenantForImport(page, config, target) {
  // 与目录模式 switchTenant 一致：切单位后被重定向到登录页时自动重新登录并重试，
  // 三次仍失败才抛出明确的「请重新登录」诊断，避免 ReferenceError 吞掉原因。
  let lastError;
  for (let attempt = 1; attempt <= 3; attempt += 1) {
    log(`切换单位：${target.key} -> ${target.company}`);
    try {
      await openTenantImportPage(page, config, target);
      return;
    } catch (error) {
      lastError = error;
    }
    if (attempt < 3) {
      log(`导入页面未就绪，正在自动重新登录并重试（${attempt}/3）：${lastError.message}`);
      await ensureLogin(page.context(), config);
      await sleep(3000);
    }
  }
  throw lastError ?? new Error('进入私有数据导入页面时登录态失效，请先重新登录。');
}

async function postBatch(context, config, payloadFiles, fields) {
  const { body, contentType } = buildMultipart(payloadFiles, fields);
  checkpoint();
  const startedAt = Date.now();
  const label = `${payloadFiles.length} 个文件`;
  const heartbeat = setInterval(() => {
    const elapsed = Math.round((Date.now() - startedAt) / 1000);
    log(`服务器仍在处理${label}，已等待 ${elapsed} 秒`);
  }, 15_000);
  try {
    const response = await context.request.post(`${config.baseUrl}/gdfire/api/data/personal/import`, {
      headers: { 'content-type': contentType },
      data: body,
      timeout: 300_000,
    }).catch(() => {
      throw batchError('上传连接中断或超时，提交结果待核验。', 4);
    });
    if (response.status() >= 400) {
      throw batchError(`上传失败 HTTP ${response.status()}，提交结果待核验。`, 4);
    }
    const text = await response.text();
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw batchError('上传响应格式异常，请核验提交状态。', 5);
    }
    if (parsed?.retCode && parsed.retCode !== 'T200') {
      throw batchError('平台未返回成功回执，提交结果待核验。', 5);
    }
    try {
      return parseImportResponse(parsed);
    } catch {
      throw batchError('上传回执格式异常，提交结果待核验。', 5);
    }
  } finally {
    clearInterval(heartbeat);
  }
}

/** 返回 undefined 表示查询失败（未登录、参数被拒等），空数组才是“确实没有记录”。 */
async function fetchImportStatus(context, config, dates) {
  const start = dates[0];
  const end = dates[dates.length - 1];
  // 与页面同款：dataTypes 需重复传（数组参数），固定覆盖现货、功率预测、月度三类。
  const query = [
    `startTime=${start}`,
    `endTime=${end}`,
    `currentTime=${start}`,
    'dataTypes=TRADE',
    'dataTypes=POWER_GENERATE',
    'dataTypes=MONTH',
  ].join('&');
  const response = await context.request.get(`${config.baseUrl}/gdfire/api/data/personal?${query}`, {
    timeout: 30_000,
  }).catch(() => undefined);
  if (!response || response.status() >= 400) return undefined;
  const body = await response.json().catch(() => undefined);
  if (body?.retCode !== 'T200') return undefined;
  const rows = body?.data?.data ?? body?.data?.records ?? body?.data;
  return Array.isArray(rows) ? rows : undefined;
}

function formatStatusRow(row) {
  const units = Array.isArray(row.units) ? row.units.join('、') : row.units;
  const source = sourceName(row.personalDataSource);
  return [
    String(row.date ?? '').slice(0, 10),
    row.dataType,
    units,
    source ? `来源:${source}` : '',
    String(row.importStatus) === '1' ? '已上传' : '未上传',
    row.updateTime,
  ].filter(Boolean).join(' | ');
}

function shanghaiToday() {
  return new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
}

async function runStatus(config, args) {
  const target = resolveTarget(args.unit);
  const day = args.date ?? shanghaiToday();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) throw new Error(`日期格式应为 YYYY-MM-DD：${day}`);
  log(`单元：${target.key} -> ${target.company}`);
  log(`查询日期：${day}`);

  const releaseLock = await acquireAuthLock(config, undefined, log);
  let browser;
  let context;
  try {
    ({ browser, context } = await launchContext(config));
    await ensureLogin(context, config);
    const page = await context.newPage();
    await switchTenantForImport(page, config, target);
    const rows = await fetchImportStatus(context, config, [day]);
    if (rows === undefined) throw new Error('数据状态查询失败，请检查登录态或接口是否变更。');
    log(`共 ${rows.length} 条记录：`);
    for (const row of rows) log(`   ${formatStatusRow(row)}`);
    await saveAuthState(context, config);
  } finally {
    await context?.close().catch(() => {});
    await browser?.close().catch(() => {});
    await releaseLock();
  }
}

async function runBatch(config, args) {
  const target = resolveTarget(args.unit);
  const sourceMap = buildSourceMap({ source: args.powerSource }, target.energyType);
  const fields = { personalDataTypeSourceMap: JSON.stringify(sourceMap) };
  if (args.summaryType === 'formal' || args.summaryType === 'temporary') {
    fields['customParams[summaryType]'] = args.summaryType === 'temporary' ? '2' : '1';
  }

  const directory = dataPath(path.resolve(rootDir, '../../.toolbox/batch-upload'));
  const inspect = async () => reviewBatch({
    directory,
    retentionDays: (await uploadRetention(directory)) ?? null,
    scope: [config.baseUrl, target.tenantId, fields],
    paths: args.files,
    date: args.date,
  });
  if (args.reviewOnly) {
    const { review } = await inspect();
    console.log(JSON.stringify(review));
    return;
  }
  const releaseLock = await acquireAuthLock(config, undefined, log, checkpoint);
  let browser;
  let context;
  try {
    const plan = await inspect();
    const { review } = plan;
    if (args.batchReview ? args.batchReview !== review.token : review.previous.length > 0) {
      throw batchError('已有上传记录或文件发生变化。请重新确认，命令行请先用 --review-only 核对，再传 --batch-review。', 3);
    }
    const pruned = await saveBatchCleanup(plan);
    if (pruned) log('已清理 ' + pruned + ' 条过期上传记录。');
    if (review.invalid.length) log('跳过无效或重复文件，序号：' + review.invalid.join('、'));
    ({ browser, context } = await launchContext(config));
    await ensureLogin(context, config);
    const page = await context.newPage();
    checkpoint();
    await switchTenantForImport(page, config, target);
    await saveAuthState(context, config);
    await uploadReviewed(plan, {
      sources: sourceMap, checkpoint, log,
      post: payload => postBatch(context, config, payload, fields),
      fetchStatus: dates => fetchImportStatus(context, config, dates),
    });
  } finally {
    await context?.close().catch(() => {});
    await browser?.close().catch(() => {});
    await releaseLock();
  }
}

async function loginOnly(config) {
  const releaseLock = await acquireAuthLock(config, undefined, log);
  let browser;
  let context;
  try {
    ({ browser, context } = await launchContext(config));
    await ensureLogin(context, config);
    await saveAuthState(context, config);
    log('登录态已保存。');
  } finally {
    await context?.close().catch(() => {});
    await browser?.close().catch(() => {});
    await releaseLock();
  }
}

async function main() {
  const args = parseArgs(process.argv);
  if ((args.reviewOnly || args.batchReview) && args.mode !== 'batch') {
    throw new Error('上传核对参数仅适用于 --batch。');
  }
  const config = await loadConfig(args);

  if (args.mode === 'login') {
    await loginOnly(config);
    return;
  }

  if (args.mode === 'batch') {
    await runBatch(config, args);
    return;
  }

  if (args.mode === 'status') {
    await runStatus(config, args);
    return;
  }

  const plan = args.reviewManifest
    ? await collectReviewedPlan(config.sourceDir, args.reviewManifest)
    : await collectPlan(config.sourceDir);
  printPlan(plan);

  if (args.mode === 'plan') {
    log('');
    log('当前为预览模式。确认无误后运行 --execute。');
    return;
  }

  if (plan.length === 0) {
    throw new Error('没有可上传文件，已停止。');
  }
  await executeUpload(plan, config);
  log('全部上传完成。');
}

main().catch((error) => {
  if (error instanceof TaskCancelled) {
    log(error.message);
    process.exitCode = 130;
    return;
  }
  if (error.login_kind && process.env.TOOLBOX_CLI_PROTOCOL === '1') {
    console.log('TOOLBOX_ERROR=' + JSON.stringify({
      code: ['network', 'server'].includes(error.login_kind) ? 'network' : 'authentication',
      stage: 'login', login_kind: error.login_kind,
      exception_type: 'LoginError', message: error.message,
    }));
  }
  const detail = error?.stack || error?.message || String(error);
  console.error(redact(detail).split('\nCall log:')[0]);
  process.exitCode = error.batchExit ?? 1;
});
