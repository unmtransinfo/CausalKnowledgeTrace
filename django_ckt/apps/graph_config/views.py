"""
Views for graph configuration.
"""
from django.shortcuts import render
from django.views.generic import TemplateView
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django.conf import settings
from apps.core.models import SubjectSearch, ObjectSearch
import json
import yaml
import os
import logging
import tempfile
import uuid
from datetime import datetime
from django.utils import timezone

from . import jobs

logger = logging.getLogger(__name__)

# Kept as thin wrappers for any caller that still imports them
_get_task = jobs.get_task
_set_task = jobs.set_task


class _IndentedListDumper(yaml.Dumper):
    """Custom YAML dumper that indents list items under their parent key."""
    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


class GraphConfigView(TemplateView):
    """
    Main graph configuration view.
    """
    template_name = 'graph_config/config.html'

    def _load_default_config(self):
        """Load default configuration from default_config.yaml."""
        config_path = os.path.join(settings.BASE_DIR, 'config', 'default_config.yaml')
        try:
            with open(config_path, 'r') as f:
                return yaml.safe_load(f)
        except (FileNotFoundError, yaml.YAMLError):
            return {}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['page_title'] = 'Graph Configuration'
        context['active_tab'] = 'create_graph'

        # Load defaults from YAML config file
        defaults = self._load_default_config()

        # Generate year range for publication year cutoff dropdown
        current_year = datetime.now().year
        context['year_range'] = range(1980, current_year + 2)  # 1980 to current year + 1
        context['default_year'] = defaults.get('pub_year_cutoff', 2015)

        # CUI defaults as comma-separated strings for selected fields
        exposure_cuis = defaults.get('exposure_cuis', [])
        outcome_cuis = defaults.get('outcome_cuis', [])
        blocklist_cuis = defaults.get('blocklist_cuis') or []

        context['default_exposure_cuis_selected'] = ', '.join(exposure_cuis) if exposure_cuis else ''
        context['default_outcome_cuis_selected'] = ', '.join(outcome_cuis) if outcome_cuis else ''
        context['default_blocklist_cuis_selected'] = ', '.join(blocklist_cuis) if blocklist_cuis else ''

        # Scalar defaults
        context['default_exposure_name'] = defaults.get('exposure_name', '')
        context['default_outcome_name'] = defaults.get('outcome_name', '')
        context['default_degree'] = defaults.get('degree', 3)
        context['default_min_pmids_degree1'] = defaults.get('min_pmids_degree1', 10)
        context['default_min_pmids_degree2'] = defaults.get('min_pmids_degree2', 100)
        context['default_min_pmids_degree3'] = defaults.get('min_pmids_degree3', 200)
        context['default_predication_type'] = defaults.get('predication_type', 'CAUSES')
        context['default_semmeddb_version'] = defaults.get('SemMedDBD_version', 'heuristic')

        return context


@require_http_methods(["GET"])
def search_cui(request):
    """
    API endpoint to search for CUIs by name.
    Supports type='subject' (exposure), 'object' (outcome), or 'both' (blocklist).
    """
    try:
        query = request.GET.get('q', '')
        search_type = request.GET.get('type', 'subject')  # 'subject', 'object', or 'both'

        if len(query) < 3:
            return JsonResponse({
                'success': True,
                'results': []
            })

        def _serialize(qs):
            """Serialize a queryset of SubjectSearch or ObjectSearch rows."""
            return [
                {
                    'cui': r.cui,
                    'name': r.name,
                    'semtype': r.semtype or [],
                    'semtype_definition': r.semtype_definition or [],
                }
                for r in qs
            ]

        if search_type == 'subject':
            results = SubjectSearch.objects.filter(name__icontains=query)
            cui_list = _serialize(results)
        elif search_type == 'object':
            results = ObjectSearch.objects.filter(name__icontains=query)
            cui_list = _serialize(results)
        else:
            # 'both' — query both tables and combine, dedup by CUI
            subj = SubjectSearch.objects.filter(name__icontains=query)
            obj = ObjectSearch.objects.filter(name__icontains=query)
            seen = set()
            cui_list = []
            for r in list(subj) + list(obj):
                if r.cui not in seen:
                    seen.add(r.cui)
                    cui_list.append({
                        'cui': r.cui,
                        'name': r.name,
                        'semtype': r.semtype or [],
                        'semtype_definition': r.semtype_definition or [],
                    })

        return JsonResponse({
            'success': True,
            'results': cui_list
        })
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=400)


@require_http_methods(["POST"])
def generate_graph(request):
    """
    API endpoint to generate a new knowledge graph.
    Saves configuration to user_input.yaml and initiates graph generation.
    """
    try:
        data = json.loads(request.body)

        # Extract and parse CUIs from comma-separated strings
        exposure_cuis_str = data.get('exposure_cuis', '')
        outcome_cuis_str = data.get('outcome_cuis', '')
        blocklist_cuis_str = data.get('blocklist_cuis', '')

        # Parse CUIs into lists (remove whitespace and filter empty strings)
        exposure_cuis = [cui.strip() for cui in exposure_cuis_str.split(',') if cui.strip()]
        outcome_cuis = [cui.strip() for cui in outcome_cuis_str.split(',') if cui.strip()]
        blocklist_cuis = [cui.strip() for cui in blocklist_cuis_str.split(',') if cui.strip()] if blocklist_cuis_str else None

        # Extract other parameters
        exposure_name = data.get('exposure_name', '').replace(' ', '_')
        outcome_name = data.get('outcome_name', '').replace(' ', '_')
        degree = int(data.get('degree', 3))
        min_pmids_degree1 = int(data.get('min_pmids_degree1', 10))
        min_pmids_degree2 = int(data.get('min_pmids_degree2', 100))
        min_pmids_degree3 = int(data.get('min_pmids_degree3', 200))
        pub_year_cutoff = int(data.get('pub_year_cutoff', 2015))

        # Handle predication_type (can be array or string)
        predication_type = data.get('predication_type', 'CAUSES')
        if isinstance(predication_type, list):
            predication_type = ','.join(predication_type)

        semmeddb_version = data.get('semmeddb_version', 'heuristic')

        # Validate required fields
        if not exposure_cuis or not outcome_cuis:
            return JsonResponse({
                'success': False,
                'error': 'Exposure CUIs and Outcome CUIs are required'
            }, status=400)

        if not exposure_name or not outcome_name:
            return JsonResponse({
                'success': False,
                'error': 'Exposure Name and Outcome Name are required'
            }, status=400)

        # Create configuration dictionary matching user_input.yaml structure
        config = {
            'exposure_cuis': exposure_cuis,
            'outcome_cuis': outcome_cuis,
            'blocklist_cuis': blocklist_cuis,
            'exposure_name': exposure_name,
            'outcome_name': outcome_name,
            'min_pmids_degree1': min_pmids_degree1,
            'min_pmids_degree2': min_pmids_degree2,
            'min_pmids_degree3': min_pmids_degree3,
            'pub_year_cutoff': pub_year_cutoff,
            'degree': degree,
            'predication_type': predication_type,
            'SemMedDBD_version': semmeddb_version,
            # Sentences are loaded on demand in the viewer; embedding them
            # makes the build much slower and the files much larger.
            'include_sentences': bool(data.get('include_sentences', False)),
        }
        force_rebuild = bool(data.get('force', False))

        # Create a unique task ID for tracking this graph creation
        task_id = str(uuid.uuid4())

        # Keep writing user_input.yaml as a record of the last request (it is
        # synced to the host via volume mount). The job itself uses its own
        # private copy, so concurrent requests cannot overwrite each other.
        yaml_path = os.path.join(os.path.dirname(settings.BASE_DIR), 'user_input.yaml')
        if str(settings.BASE_DIR.parent) == '/':
            yaml_path = os.path.join(str(settings.BASE_DIR), 'user_input.yaml')
        try:
            with open(yaml_path, 'w') as f:
                yaml.dump(config, f, Dumper=_IndentedListDumper,
                          default_flow_style=False, sort_keys=False)
        except OSError:
            logger.warning("Could not write %s (not needed by the job)", yaml_path)

        # Build a descriptive graph name for the notification
        graph_name = f"{exposure_name}_to_{outcome_name}_degree{degree}"

        # Read database credentials from environment variables
        db_host = os.environ.get('DB_HOST', 'localhost')
        db_port = os.environ.get('DB_PORT', '5433')
        db_user = os.environ.get('DB_USER', 'rajesh')
        db_password = os.environ.get('DB_PASSWORD', 'Software292')
        db_name = os.environ.get('DB_NAME', 'causalehr')

        # Build the graph creation command
        # Determine project root for running pushkin.py
        if str(settings.BASE_DIR.parent) == '/':
            project_root = str(settings.BASE_DIR)
        else:
            project_root = str(settings.BASE_DIR.parent)
        
        # Check if pushkin.py is available, adjust path based on docker vs native
        pushkin_py = 'graph_creation/pushkin.py'
        if os.path.exists(os.path.join(project_root, pushkin_py)):
            pushkin_script = os.path.join(project_root, pushkin_py)
        else:
            pushkin_script = pushkin_py
            
        result_dir = os.path.join(project_root, 'graph_creation', 'result')
        base_info = {
            'graph_name': graph_name,
            'exposure_name': exposure_name,
            'outcome_name': outcome_name,
            'degree': degree,
        }
        fingerprint = jobs.config_fingerprint(config)

        # 1. Same settings already built and files still on disk: reuse them.
        if not force_rebuild:
            manifest = jobs.find_reusable_result(result_dir, graph_name, fingerprint)
            if manifest:
                message = (f'Graph "{graph_name}" was already built with these settings '
                           f'({manifest.get("built_at", "")[:16].replace("T", " ")} UTC). '
                           f'Reusing it.')
                jobs.set_task(task_id, dict(base_info, status='completed', reused=True,
                                            message=message))
                return JsonResponse(dict(base_info, success=True, status='completed',
                                         reused=True, task_id=task_id, message=message))

            # 2. Identical request already queued or running: follow that one.
            running = jobs.running_task_for(fingerprint)
            if running:
                return JsonResponse(dict(base_info, success=True, status='running',
                                         task_id=running,
                                         message=f'An identical request for "{graph_name}" '
                                                 f'is already in progress. Following it.'))

        # 3. Otherwise start a new build.
        # The YAML path is added by the job; the password travels in env.
        cmd = [
            'python', pushkin_script,
            '--dbname', db_name,
            '--user', db_user,
            '--host', db_host,
            '--port', db_port,
            '--output-dir', result_dir,
            '--verbose',
        ]
        job = {
            'cmd': cmd,
            'cwd': project_root,
            'env': {
                'DB_PASSWORD': db_password,
                'GRAPH_STATEMENT_TIMEOUT': jobs.GRAPH_STATEMENT_TIMEOUT,
            },
            'graph_name': graph_name,
            'result_dir': result_dir,
            'fingerprint': fingerprint,
            'config': config,
        }

        jobs.set_task(task_id, dict(
            base_info, status='queued',
            message=f'Graph generation for "{graph_name}" (Degree {degree}) is queued...',
            queued_at=timezone.now().isoformat()))
        jobs.mark_inflight(fingerprint, task_id)
        backend = jobs.enqueue_graph_job(task_id, job)
        logger.info("Graph job %s for %s started via %s", task_id, graph_name, backend)

        return JsonResponse(dict(
            base_info, success=True, status='queued', task_id=task_id,
            message=f'Graph generation for "{graph_name}" has been started. '
                    f'This may take several minutes.',
            config_path=str(yaml_path)))
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=400)


@require_http_methods(["GET"])
def check_generation_status(request, task_id):
    """Check status of graph generation task"""
    task = _get_task(task_id)
    
    if not task:
        return JsonResponse({
            'status': 'not_found',
            'message': 'Task not found or expired'
        }, status=404)
    
    return JsonResponse(task)

