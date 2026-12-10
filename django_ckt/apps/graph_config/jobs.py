"""
Graph-creation jobs: status tracking, result reuse and queueing.

A job runs graph_creation/pushkin.py as a subprocess. Where it runs depends
on GRAPH_QUEUE_BACKEND:

  thread (default)  a background thread inside the web process (old behaviour)
  rq                a Redis queue processed by a separate worker container
                    (`python manage.py rqworker graphs`); one worker runs one
                    job at a time, so large jobs no longer compete for the DB.

The default stays `thread`, so a deployment that does not set the variable
behaves as before.
"""
import hashlib
import json
import logging
import os
import subprocess
import tempfile
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# How long task status is kept. Must outlive the longest job, otherwise the
# status page reports "expired" while the job is still running.
TASK_STATUS_TTL = int(os.environ.get('GRAPH_TASK_STATUS_TTL', str(7 * 24 * 3600)))

# Hard limit for one graph job, in seconds.
GRAPH_CREATION_TIMEOUT = int(os.environ.get('GRAPH_CREATION_TIMEOUT', '7200'))

# Statement timeout for the job's own DB connection (Postgres units).
# Only the graph job's connection gets this; the server setting is unchanged.
GRAPH_STATEMENT_TIMEOUT = os.environ.get('GRAPH_STATEMENT_TIMEOUT', '30min')

QUEUE_NAME = 'graphs'


def queue_backend():
    return os.environ.get('GRAPH_QUEUE_BACKEND', 'thread').strip().lower()


# ---------------------------------------------------------------------------
# Task status (shared across processes through the Django cache)
# ---------------------------------------------------------------------------
def get_task(task_id):
    data = cache.get(f'graph_task_{task_id}')
    return json.loads(data) if data else None


def set_task(task_id, task_data):
    task_data = dict(task_data)
    task_data['updated_at'] = datetime.now(dt_timezone.utc).isoformat()
    cache.set(f'graph_task_{task_id}', json.dumps(task_data), timeout=TASK_STATUS_TTL)


def update_task(task_id, **fields):
    task = get_task(task_id) or {}
    task.update(fields)
    set_task(task_id, task)


# ---------------------------------------------------------------------------
# Result reuse
# ---------------------------------------------------------------------------
# Settings that change the graph. Names (exposure/outcome) are included
# because they decide the output file names.
FINGERPRINT_KEYS = (
    'exposure_cuis', 'outcome_cuis', 'blocklist_cuis', 'exposure_name', 'outcome_name',
    'min_pmids_degree1', 'min_pmids_degree2', 'min_pmids_degree3',
    'degree', 'predication_type', 'SemMedDBD_version', 'include_sentences',
)


def config_fingerprint(config):
    """Stable hash of the settings that determine a graph's content."""
    normalized = {}
    for key in FINGERPRINT_KEYS:
        value = config.get(key)
        if key in ('exposure_cuis', 'outcome_cuis', 'blocklist_cuis'):
            value = sorted(value or [])
        elif key == 'predication_type':
            value = sorted(p.strip().upper() for p in str(value or '').split(',') if p.strip())
        normalized[key] = value
    # Different database contents => different graphs
    normalized['_db'] = [os.environ.get('DB_PREDICATION_SCHEMA', 'public'),
                         os.environ.get('DB_PREDICATION_TABLE', 'predication')]
    raw = json.dumps(normalized, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def build_manifest_path(result_dir, graph_name):
    # Hidden sub-folder, so the Data Upload list does not show it as a graph
    return os.path.join(result_dir, '.builds', f'{graph_name}.json')


def log_path_for(result_dir, task_id):
    return os.path.join(result_dir, '.logs', f'{task_id}.log')


def output_files(result_dir, graph_name):
    return [os.path.join(result_dir, f'{graph_name}.json'),
            os.path.join(result_dir, f'{graph_name}_causal_assertions.json')]


def find_reusable_result(result_dir, graph_name, fingerprint):
    """Return the build manifest if this exact configuration was already built
    and its output files are still on disk; otherwise None."""
    path = build_manifest_path(result_dir, graph_name)
    try:
        with open(path) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        return None
    if manifest.get('fingerprint') != fingerprint:
        return None
    # Files must still be exactly the ones this build wrote (not replaced by
    # an upload or a different build with the same name).
    recorded = manifest.get('files') or {}
    for path in output_files(result_dir, graph_name):
        name = os.path.basename(path)
        try:
            if os.stat(path).st_mtime_ns != recorded.get(name):
                return None
        except OSError:
            return None
    return manifest


def write_build_manifest(result_dir, graph_name, fingerprint, config, task_id, duration_s):
    manifest = {
        'fingerprint': fingerprint,
        'graph_name': graph_name,
        'task_id': task_id,
        'built_at': datetime.now(dt_timezone.utc).isoformat(),
        'duration_seconds': round(duration_s, 1),
        'config': config,
        'files': {os.path.basename(p): os.stat(p).st_mtime_ns
                  for p in output_files(result_dir, graph_name) if os.path.isfile(p)},
    }
    path = build_manifest_path(result_dir, graph_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w') as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, path)


def running_task_for(fingerprint):
    """Task id of an identical job that is queued or running, if any."""
    task_id = cache.get(f'graph_inflight_{fingerprint}')
    if not task_id:
        return None
    task = get_task(task_id)
    if task and task.get('status') in ('queued', 'running'):
        return task_id
    return None


def mark_inflight(fingerprint, task_id):
    cache.set(f'graph_inflight_{fingerprint}', task_id,
              timeout=GRAPH_CREATION_TIMEOUT + 3600)


def clear_inflight(fingerprint, task_id):
    if cache.get(f'graph_inflight_{fingerprint}') == task_id:
        cache.delete(f'graph_inflight_{fingerprint}')


# ---------------------------------------------------------------------------
# The job itself
# ---------------------------------------------------------------------------
def _tail(path, max_chars=1500):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_chars))
            return f.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def _write_yaml(config):
    """Write this job's config to its own temp file (one per job, so two
    concurrent requests can never overwrite each other's settings)."""
    import yaml

    class _IndentedListDumper(yaml.Dumper):
        def increase_indent(self, flow=False, indentless=False):
            return super().increase_indent(flow, False)

    fd, path = tempfile.mkstemp(prefix='ckt_graph_', suffix='.yaml')
    with os.fdopen(fd, 'w') as f:
        yaml.dump(config, f, Dumper=_IndentedListDumper,
                  default_flow_style=False, sort_keys=False)
    return path


def run_graph_job(task_id, job):
    """Run one graph build. ``job`` is a plain dict (it travels through Redis):

    cmd (pushkin command without --yaml-config), cwd, env (extra env vars),
    graph_name, result_dir, fingerprint, config.
    """
    import time

    graph_name = job['graph_name']
    started = time.monotonic()
    update_task(task_id, status='running',
                message=f'Graph generation for "{graph_name}" is in progress...',
                started_at=datetime.now(dt_timezone.utc).isoformat())
    logger.info("Starting graph creation: %s (task %s)", graph_name, task_id)

    # The DB password is passed through the environment rather than the
    # command line, so it does not show up in `ps` output.
    env = os.environ.copy()
    env.update(job.get('env') or {})
    log_path = log_path_for(job['result_dir'], task_id)
    yaml_path = None
    try:
        yaml_path = _write_yaml(job['config'])
        cmd = list(job['cmd']) + ['--yaml-config', yaml_path]
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        # Output goes to a log file instead of being held in memory.
        with open(log_path, 'w') as log:
            result = subprocess.run(
                cmd, cwd=job['cwd'], env=env,
                stdout=log, stderr=subprocess.STDOUT, text=True,
                timeout=GRAPH_CREATION_TIMEOUT,
            )
        duration = time.monotonic() - started

        if result.returncode == 0:
            try:
                write_build_manifest(job['result_dir'], graph_name, job['fingerprint'],
                                     job['config'], task_id, duration)
            except OSError:
                logger.exception("Could not write build manifest for %s", graph_name)
            logger.info("Graph created: %s in %.0fs", graph_name, duration)
            update_task(task_id, status='completed',
                        message=f'Graph "{graph_name}" created successfully '
                                f'in {duration / 60:.1f} min.',
                        duration_seconds=round(duration, 1))
        else:
            logger.error("Graph creation failed: %s (exit %s)", graph_name, result.returncode)
            update_task(task_id, status='failed',
                        message='Graph creation failed. Last output:\n' + _tail(log_path),
                        duration_seconds=round(duration, 1))
    except subprocess.TimeoutExpired:
        hours = GRAPH_CREATION_TIMEOUT / 3600
        logger.error("Graph creation timed out: %s after %.1f h", graph_name, hours)
        update_task(task_id, status='failed',
                    message=f'Graph creation timed out after {hours:.1f} hours.')
    except Exception as exc:  # noqa: BLE001 - report any failure to the user
        logger.exception("Graph creation error: %s", graph_name)
        update_task(task_id, status='failed', message=f'Unexpected error: {exc}')
    finally:
        clear_inflight(job['fingerprint'], task_id)
        if yaml_path:
            try:
                os.remove(yaml_path)
            except OSError:
                pass


def enqueue_graph_job(task_id, job):
    """Start the job on the configured backend. Returns the backend used."""
    backend = queue_backend()
    if backend == 'rq':
        try:
            import django_rq
            queue = django_rq.get_queue(QUEUE_NAME)
            queue.enqueue(run_graph_job, task_id, job, job_id=task_id,
                          job_timeout=GRAPH_CREATION_TIMEOUT + 600,
                          result_ttl=24 * 3600, failure_ttl=7 * 24 * 3600)
            return 'rq'
        except Exception:  # noqa: BLE001 - fall back rather than lose the request
            logger.exception("Could not enqueue graph job on Redis; running in a thread instead")

    import threading
    thread = threading.Thread(target=run_graph_job, args=(task_id, job), daemon=True)
    thread.start()
    return 'thread'
