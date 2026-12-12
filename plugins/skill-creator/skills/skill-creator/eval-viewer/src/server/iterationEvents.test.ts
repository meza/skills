import { realpathSync, watch } from 'node:fs';
import { mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { beforeEach, expect, it, vi } from 'vitest';
import { writeSampleIteration, writeSampleWorkspaceWithHistory } from '../../tests/fixtures/sampleIteration.js';
import { vol } from '../../tests/support/memfs.js';
import { createIterationEventHub, watchableDirectory } from './iterationEvents.js';

vi.mock('./artifactSchemas.js', async () => await import('../../tests/support/fakeArtifactSchemas.js'));

const logger = {
  error: vi.fn(),
  info: vi.fn(),
  warn: vi.fn()
};
const SHORT_ITERATION_WRITE_SETTLE_DELAY_MS = 250;
const FAILED_ITERATION = 2;
const NEXT_REVIEWABLE_ITERATION = 3;

beforeEach(() => {
  vol.reset();
  vi.mocked(watch).mockClear();
  vi.mocked(watch).mockImplementation(() => ({ close: vi.fn(), on: vi.fn() }) as never);
  logger.error.mockClear();
  logger.info.mockClear();
  logger.warn.mockClear();
});

it('emits when a watched filesystem change reveals a newer iteration', async () => {
  const root = join('/memory', 'events');
  await writeSampleWorkspaceWithHistory(root);
  await mkdir(join(root, 'results', 'notes'));
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  const unsubscribe = hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();

  await writeSampleIteration(join(root, 'results', 'iteration-2'), { iteration: 2 });
  resultsWatcherCallback('rename', 'iteration-2');

  await vi.waitFor(() => {
    expect(send).toHaveBeenCalledWith({
      iterations: [0, 1, 2],
      latestIteration: 2
    });
  });
  expect(logger.info).toHaveBeenCalledWith(
    expect.objectContaining({ latestIteration: 2 }),
    'iteration_notifier_new_iteration_detected'
  );

  unsubscribe();
  await writeSampleIteration(join(root, 'results', 'iteration-3'), { iteration: 3 });
  resultsWatcherCallback('rename', 'iteration-3');
  await waitForNotifierCheck({ discoveredLatestIteration: 3, trigger: 'immediate' });
  expect(send).toHaveBeenCalledTimes(1);

  hub.close();
  for (const result of vi.mocked(watch).mock.results) {
    expect(result.value.close).toHaveBeenCalled();
  }
});

it('does not emit when a filesystem change leaves the latest iteration unchanged', async () => {
  const root = join('/memory', 'same-latest');
  await writeSampleWorkspaceWithHistory(root);
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();

  resultsWatcherCallback('change', 'run_manifest.json');

  await waitForNotifierCheck({ discoveredLatestIteration: 1, knownLatestIteration: 1 });
  expect(send).not.toHaveBeenCalled();
  resultsWatcherCallback('rename', null);
  await waitForNotifierLog({ filename: null }, 'iteration_notifier_fs_event');
  hub.close();
});

it('rechecks after a filesystem event so newly visible iteration directories are watched', async () => {
  vi.useFakeTimers();
  const root = join('/memory', 'delayed-directory');
  await writeSampleWorkspaceWithHistory(root, { iteration: 1 });
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();

  resultsWatcherCallback('rename', 'iteration-2');
  await writeSampleIteration(join(root, 'results', 'iteration-2'), { iteration: 2 });
  await vi.advanceTimersByTimeAsync(SHORT_ITERATION_WRITE_SETTLE_DELAY_MS);

  await vi.waitFor(() => {
    expect(send).toHaveBeenCalledWith({
      iterations: [0, 1, 2],
      latestIteration: 2
    });
  });
  hub.close();
  vi.useRealTimers();
});

it('logs refresh failures without emitting or rejecting from filesystem callbacks', async () => {
  const root = join('/memory', 'failed-check');
  await writeSampleWorkspaceWithHistory(root, { iteration: 1 });
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();
  await writeFile(join(root, 'results', 'iteration-1', 'aggregated_results.json'), '{', 'utf-8');

  resultsWatcherCallback('change', 'aggregated_results.json');

  await vi.waitFor(() => {
    expect(logger.error).toHaveBeenCalledWith(
      expect.objectContaining({ trigger: 'immediate' }),
      'iteration_notifier_check_failed'
    );
  });
  expect(send).not.toHaveBeenCalled();
  hub.close();
});

it('does not announce a newer iteration until the iteration can be loaded', async () => {
  const root = join('/memory', 'partial-iteration');
  await writeSampleWorkspaceWithHistory(root, { iteration: 1 });
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();
  const nextIterationRoot = join(root, 'results', 'iteration-2');
  await mkdir(nextIterationRoot, { recursive: true });
  await writeFile(join(nextIterationRoot, 'run_manifest.json'), '{"runs":[]}', 'utf-8');

  resultsWatcherCallback('rename', 'iteration-2');
  await vi.waitFor(() => {
    expect(logger.error).toHaveBeenCalledWith(
      expect.objectContaining({ trigger: 'immediate' }),
      'iteration_notifier_check_failed'
    );
  });
  expect(send).not.toHaveBeenCalled();

  await writeSampleIteration(nextIterationRoot, { iteration: 2 });
  resultsWatcherCallback('change', 'run_manifest.json');
  await vi.waitFor(() => {
    expect(send).toHaveBeenCalledWith({
      iterations: [0, 1, 2],
      latestIteration: 2
    });
  });
  hub.close();
});

it('does not announce a failed iteration and later announces the next reviewable iteration', async () => {
  const root = join('/memory', 'failed-iteration');
  await writeSampleWorkspaceWithHistory(root, { iteration: 1 });
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();
  const failedIterationRoot = join(root, 'results', `iteration-${FAILED_ITERATION}`);
  await writeSampleIteration(failedIterationRoot, { iteration: FAILED_ITERATION });
  const manifestPath = join(failedIterationRoot, 'run_manifest.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf-8'));
  manifest.runs[0].execution_status = 'grading_error';
  manifest.runs[0].error = 'grader returned invalid output';
  await writeFile(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`, 'utf-8');
  await rm(join(failedIterationRoot, 'eval-1', 'skill', 'grading.json'));

  resultsWatcherCallback('rename', `iteration-${FAILED_ITERATION}`);
  await waitForNotifierCheck({ discoveredLatestIteration: 1, trigger: 'immediate' });
  expect(send).not.toHaveBeenCalled();
  expect(logger.error).not.toHaveBeenCalledWith(expect.anything(), 'iteration_notifier_check_failed');

  await writeSampleIteration(join(root, 'results', `iteration-${NEXT_REVIEWABLE_ITERATION}`), {
    iteration: NEXT_REVIEWABLE_ITERATION
  });
  resultsWatcherCallback('rename', `iteration-${NEXT_REVIEWABLE_ITERATION}`);
  await vi.waitFor(() => {
    expect(send).toHaveBeenCalledWith({
      iterations: [0, 1, NEXT_REVIEWABLE_ITERATION],
      latestIteration: NEXT_REVIEWABLE_ITERATION
    });
  });
  hub.close();
});

it('runs one follow-up check when filesystem events arrive during an active check', async () => {
  const root = join('/memory', 'follow-up-check');
  await writeSampleWorkspaceWithHistory(root, { iteration: 1 });
  const hub = await createIterationEventHub(root, logger);
  const send = vi.fn();
  hub.subscribe(send);
  const resultsWatcherCallback = firstWatcherCallback();

  await writeSampleIteration(join(root, 'results', 'iteration-2'), { iteration: 2 });
  resultsWatcherCallback('rename', 'iteration-2');
  resultsWatcherCallback('change', 'run_manifest.json');

  await vi.waitFor(() => {
    expect(logger.info).toHaveBeenCalledWith(
      expect.objectContaining({ discoveredLatestIteration: 2, trigger: 'follow-up' }),
      'iteration_notifier_checked'
    );
  });
  expect(send).toHaveBeenCalledWith({
    iterations: [0, 1, 2],
    latestIteration: 2
  });
  hub.close();
});

it('logs watcher startup failures and keeps the hub usable', async () => {
  vi.mocked(watch).mockImplementation(() => {
    throw new Error('watch unavailable');
  });
  const root = join('/memory', 'watch-failure');
  await writeSampleWorkspaceWithHistory(root);

  const hub = await createIterationEventHub(root, logger);
  const unsubscribe = hub.subscribe(vi.fn());

  expect(logger.warn).toHaveBeenCalledWith(
    expect.objectContaining({ directoryKind: 'results', error: 'watch unavailable' }),
    'iteration_notifier_watch_failed'
  );
  unsubscribe();
  hub.close();
});

it('logs asynchronous watcher errors without tearing down the hub', async () => {
  const root = join('/memory', 'watch-error');
  await writeSampleWorkspaceWithHistory(root);

  const hub = await createIterationEventHub(root, logger);

  const [firstWatchResult] = vi.mocked(watch).mock.results;
  expect(firstWatchResult).toBeDefined();
  const registeredWatcher = firstWatchResult?.value as {
    close: ReturnType<typeof vi.fn>;
    on: ReturnType<typeof vi.fn>;
  };
  const errorHandlers = registeredWatcher.on.mock.calls.filter(([event]) => event === 'error');
  expect(errorHandlers).toHaveLength(1);

  const [errorHandlerCall] = errorHandlers;
  expect(errorHandlerCall).toBeDefined();
  const errorHandler = errorHandlerCall?.[1] as (error: unknown) => void;
  errorHandler(new Error('EPERM: watch handle lost'));

  expect(logger.warn).toHaveBeenCalledWith(
    expect.objectContaining({ directoryKind: 'results', error: 'EPERM: watch handle lost' }),
    'iteration_notifier_watch_error'
  );
  hub.close();
  expect(registeredWatcher.close).toHaveBeenCalled();
});

it('passes non-Windows directories through unchanged', () => {
  expect(watchableDirectory('/memory/events')).toBe('/memory/events');
});

it('watches the native realpath spelling on Windows', () => {
  const originalPlatform = process.platform;
  Object.defineProperty(process, 'platform', { configurable: true, value: 'win32' });
  try {
    vi.mocked(realpathSync.native).mockReturnValue('C:\\Users\\runneradmin\\AppData\\Local\\Temp\\watched');
    expect(watchableDirectory('C:\\Users\\RUNNER~1\\AppData\\Local\\Temp\\watched')).toBe(
      'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\watched'
    );
  } finally {
    Object.defineProperty(process, 'platform', { configurable: true, value: originalPlatform });
  }
});

it('falls back to the given directory when the Windows realpath fails', () => {
  const originalPlatform = process.platform;
  Object.defineProperty(process, 'platform', { configurable: true, value: 'win32' });
  try {
    vi.mocked(realpathSync.native).mockImplementation(() => {
      throw new Error('ENOENT');
    });
    expect(watchableDirectory('C:\\missing')).toBe('C:\\missing');
  } finally {
    Object.defineProperty(process, 'platform', { configurable: true, value: originalPlatform });
  }
});

it('formats non-error watcher failures in the notifier log', async () => {
  vi.mocked(watch).mockImplementation(() => {
    throwWatchFailure('watch unavailable');
  });
  const root = join('/memory', 'string-watch-failure');
  await writeSampleWorkspaceWithHistory(root);

  const hub = await createIterationEventHub(root, logger);

  expect(logger.warn).toHaveBeenCalledWith(
    expect.objectContaining({ error: 'watch unavailable' }),
    'iteration_notifier_watch_failed'
  );
  hub.close();
});

async function waitForNotifierCheck(expected: Record<string, unknown>) {
  await waitForNotifierLog(expected, 'iteration_notifier_checked');
}

function throwWatchFailure(error: unknown): never {
  throw error;
}

async function waitForNotifierLog(expected: Record<string, unknown>, message: string) {
  await vi.waitFor(() => {
    expect(logger.info).toHaveBeenCalledWith(expect.objectContaining(expected), message);
  });
}

function firstWatcherCallback(): Exclude<Parameters<typeof watch>[1], undefined> {
  const callback = vi.mocked(watch).mock.calls[0]?.[1];
  if (callback === undefined) {
    throw new Error('Expected fs.watch to register before simulating a filesystem event.');
  }
  return callback as Exclude<Parameters<typeof watch>[1], undefined>;
}
