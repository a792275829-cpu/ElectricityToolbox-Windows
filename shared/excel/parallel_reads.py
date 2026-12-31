"""Bounded Qingneng reads using copies of the current company's session."""
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from queue import Queue
from threading import Event
from types import SimpleNamespace

from shared.auth.requests import AuthenticatedContext, is_read_request, session_expired
from shared.common.cancellation import TaskCancelled, checkpoint


READ_CONCURRENCY = 3
# Several read round trips are needed to offset starting independent Playwright transports.
MIN_PARALLEL_READS = 7


class _SerialReadRequired(Exception):
    pass


class _ParallelRequest:
    def __init__(self, request, base_url, rate_limited):
        self._request = request
        self._base_url = base_url
        self._rate_limited = rate_limited

    def _read(self, method, url, **kwargs):
        if not is_read_request(method, url, self._base_url):
            raise _SerialReadRequired()
        response = getattr(self._request, method)(url, **kwargs)
        if response.status == 429:
            self._rate_limited.set()
        if session_expired(response):
            response.dispose()
            raise _SerialReadRequired()
        return response

    def get(self, url, **kwargs):
        return self._read("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._read("post", url, **kwargs)


def _read_worker(queue, open_request):
    # Each worker owns its Playwright transport. The login browser stays on the caller's thread.
    with ExitStack() as stack:
        try:
            context = stack.enter_context(open_request())
        except Exception:
            context = None
        while (item := queue.get()) is not None:
            job, result, task_context = item
            try:
                if context is None:
                    raise _SerialReadRequired()
                result.set_result(task_context.run(job.read, context))
            except Exception as exc:
                result.set_exception(exc)


def run_reads(context, auth, jobs, handle, log, *, parallel):
    from playwright.sync_api import sync_playwright

    def finish(job, future=None):
        try:
            try:
                data = job.read(context) if future is None else future.result()
            except _SerialReadRequired:
                # Use the original authenticated context to refresh and restore its current company.
                checkpoint()
                data = job.read(context)
        except TaskCancelled:
            raise
        except Exception as exc:
            handle(job, None, exc)
        else:
            handle(job, data, None)

    if not parallel:
        for job in jobs:
            checkpoint()
            finish(job)
        return

    try:
        storage_state = context.storage_state()
        proxy = auth.playwright_proxy()
    except Exception:
        for job in jobs:
            checkpoint()
            finish(job)
        return
    workers_count = min(READ_CONCURRENCY, len(jobs))
    if not workers_count:
        return
    rate_limited = Event()

    @contextmanager
    def open_request():
        with sync_playwright() as playwright:
            request = playwright.request.new_context(storage_state=storage_state, proxy=proxy)
            try:
                yield SimpleNamespace(request=_ParallelRequest(request, auth.BASE_URL, rate_limited))
            finally:
                request.dispose()

    queue = Queue()
    with ThreadPoolExecutor(max_workers=workers_count) as pool:
        workers = [pool.submit(_read_worker, queue, open_request) for _ in range(workers_count)]
        try:
            for i in range(0, len(jobs), workers_count):
                checkpoint()
                if not parallel:
                    for job in jobs[i:]:
                        checkpoint()
                        finish(job)
                    break
                batch = [(job, Future()) for job in jobs[i:i + workers_count]]
                for job, future in batch:
                    queue.put((job, future, copy_context()))
                # Drain before a serial retry, so refreshing the login cannot overlap other reads.
                wait([future for _, future in batch])
                checkpoint()
                if any(isinstance(future.exception(), _SerialReadRequired) for _, future in batch):
                    log("  并发会话不可用，剩余请求改用登录会话串行读取。")
                    parallel = False
                elif rate_limited.is_set():
                    log("  网站限制请求频率，剩余请求改用登录会话串行读取。")
                    parallel = False
                for job, future in batch:
                    finish(job, future)
        finally:
            for _ in workers:
                queue.put(None)
        for worker in workers:
            worker.result()


def read_many(context, *reads):
    """Return independent read results in input order, refreshing sessions on the caller thread."""
    if len(reads) < MIN_PARALLEL_READS or not isinstance(context, AuthenticatedContext):
        values = []
        for read in reads:
            checkpoint()
            values.append(read(context))
        return tuple(values)

    values = []

    def collect(_job, value, error):
        if error is not None:
            raise error
        values.append(value)

    auth = context._auth
    jobs = [SimpleNamespace(read=read) for read in reads]
    run_reads(context, auth, jobs, collect, auth.log, parallel=True)
    return tuple(values)
