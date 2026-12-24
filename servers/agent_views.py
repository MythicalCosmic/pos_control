"""The agent protocol (`/api/agent/`): install script, agent download,
enrollment, polling, job logs and results. Agents authenticate with their own
bearer token; nothing here accepts a vendor login."""
import json

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from licenses.models import ControlEvent
from servers.models import AgentJob
from servers.services import (
    AGENT_PATH,
    POLL_SECONDS,
    agent_sha256,
    append_logs,
    authenticate_agent,
    enroll,
    finish_job,
    install_script,
    poll,
)
from vendor_api.common import audit, public_url

MAX_BODY = 512 * 1024


def _json(body, status=200):
    response = JsonResponse(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _fail(status, code, message):
    return _json({'success': False, 'code': code, 'message': message}, status)


def _body(request):
    if len(request.body) > MAX_BODY:
        return None
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


@require_GET
def install_sh(request):
    script = install_script(public_url(request, '').rstrip('/'))
    response = HttpResponse(script, content_type='text/x-shellscript; charset=utf-8')
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def agent_py(request):
    response = HttpResponse(AGENT_PATH.read_bytes(), content_type='text/x-python; charset=utf-8')
    response['X-Content-SHA256'] = agent_sha256()
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
@require_POST
def agent_enroll(request):
    body = _body(request)
    if body is None:
        return _fail(400, 'invalid_json', 'Request body must be a JSON object.')
    server, agent_token = enroll(str(body.get('enroll_token') or ''), body.get('facts'))
    if server is None:
        return _fail(401, 'enroll_token_invalid',
                     'This install command has expired or was already used. '
                     'Make a new one in the control center.')
    audit(ControlEvent.Action.AGENT_ENROLLED, server_id=server.pk, name=server.name,
          hostname=server.facts.get('hostname', ''))
    return _json({'success': True, 'data': {
        'agent_token': agent_token, 'server_id': server.pk, 'server_name': server.name,
        'poll_seconds': POLL_SECONDS,
    }})


def _agent(request):
    server = authenticate_agent(request)
    if server is None:
        return None, _fail(401, 'agent_token_invalid', 'Unknown agent token.')
    return server, None


@csrf_exempt
@require_POST
def agent_poll(request):
    server, err = _agent(request)
    if err:
        return err
    body = _body(request)
    if body is None:
        return _fail(400, 'invalid_json', 'Request body must be a JSON object.')
    job = poll(server, body)
    return _json({'success': True, 'data': {'job': job, 'poll_after_s': POLL_SECONDS}})


def _own_job(server, job_id):
    return AgentJob.objects.select_related('stack', 'server').filter(pk=job_id, server=server).first()


@csrf_exempt
@require_POST
def agent_job_log(request, job_id):
    server, err = _agent(request)
    if err:
        return err
    job = _own_job(server, job_id)
    if job is None:
        return _fail(404, 'not_found', 'Job not found.')
    body = _body(request)
    if body is None or not isinstance(body.get('lines'), list):
        return _fail(400, 'invalid_json', 'Send {"lines": [...]}.')
    if job.is_open:
        append_logs(job, body['lines'])
    job.refresh_from_db(fields=['cancel_requested', 'status'])
    return _json({'success': True, 'data': {'cancel': job.cancel_requested,
                                            'open': job.is_open}})


@csrf_exempt
@require_POST
def agent_job_finish(request, job_id):
    server, err = _agent(request)
    if err:
        return err
    job = _own_job(server, job_id)
    if job is None:
        return _fail(404, 'not_found', 'Job not found.')
    body = _body(request)
    if body is None:
        return _fail(400, 'invalid_json', 'Request body must be a JSON object.')
    job = finish_job(job, body)
    return _json({'success': True, 'data': {'status': job.status}})
