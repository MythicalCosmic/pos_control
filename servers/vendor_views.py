"""Servers, cloud stacks and jobs: vendor API (docs/API_V2.md §5)."""
from django.db import transaction
from django.utils import timezone

from licenses.models import ControlEvent
from servers.models import AgentJob, CloudStack, Server
from servers.services import (
    HOST_RE,
    IMAGE_RE,
    STACK_JOBS,
    ServerInputError,
    clean_settings,
    install_command,
    issue_enroll_token,
    job_data,
    new_stack,
    queue_job,
    reveal,
    server_data,
    stack_data,
    stack_params,
)
from tenants.models import Tenant
from vendor_api.auth import data_response, error, idempotent, parse_json, vendor_auth
from vendor_api.common import audit, public_url
from vendor_api.helpers import _field_error, _integer, _permission, _query_id, _reject_unknown_fields
from vendor_api.pagination import paginate

SERVER_FIELDS = {'name', 'provider', 'host', 'notes', 'settings'}


def _validation(errors):
    return error('validation_error', 'Validation failed.', 422, errors)


def _server_values(body, *, partial):
    errors, values = {}, {}
    if 'name' in body or not partial:
        name = str(body.get('name') or '').strip()
        if not 1 <= len(name) <= 120:
            errors['name'] = 'Give the server a name (up to 120 characters).'
        values['name'] = name
    if 'host' in body or not partial:
        host = str(body.get('host') or '').strip()
        if not HOST_RE.match(host):
            errors['host'] = 'Enter the public IP or host name.'
        values['host'] = host
    if 'provider' in body:
        provider = str(body.get('provider') or 'other')
        if provider not in Server.Provider.values:
            errors['provider'] = 'Unknown provider.'
        values['provider'] = provider
    if 'notes' in body:
        values['notes'] = str(body.get('notes') or '')[:5000]
    if 'settings' in body:
        try:
            values['config'] = clean_settings(body.get('settings'))
        except ServerInputError as exc:
            errors.update(exc.errors)
    return values, errors


@vendor_auth(methods={'GET', 'POST'})
def servers(request):
    if request.method == 'POST':
        denied = _permission(request, 'servers_manage')
        return denied or _create_server(request)
    now = timezone.now()
    return paginate(request, Server.objects.order_by('name'), lambda s: server_data(s, now=now))


@idempotent
def _create_server(request):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, SERVER_FIELDS)
    if err:
        return err
    values, errors = _server_values(body, partial=False)
    if errors:
        return _validation(errors)
    server = Server.objects.create(created_by=request.user, **values)
    audit(ControlEvent.Action.SERVER_CREATE, actor=request.user, server_id=server.pk,
          name=server.name, host=server.host)
    return data_response(server_data(server), status=201)


@vendor_auth(methods={'GET', 'PATCH'})
def server_detail(request, server_id):
    server = Server.objects.filter(pk=server_id).first()
    if server is None:
        return error('not_found', 'Server not found.', 404)
    if request.method == 'GET':
        return data_response(server_data(server))
    denied = _permission(request, 'servers_manage')
    return denied or _update_server(request, server)


@idempotent
def _update_server(request, server):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, SERVER_FIELDS)
    if err:
        return err
    values, errors = _server_values(body, partial=True)
    if errors:
        return _validation(errors)
    if 'config' in values:
        merged = dict(server.config or {})
        merged.update(values.pop('config'))
        server.config = merged
    for key, value in values.items():
        setattr(server, key, value)
    server.save()
    audit(ControlEvent.Action.SERVER_UPDATE, actor=request.user, server_id=server.pk,
          fields=sorted(body))
    return data_response(server_data(server))


@vendor_auth(permission='servers.manage', methods={'POST'})
@idempotent
def server_enroll(request, server_id):
    server = Server.objects.filter(pk=server_id).first()
    if server is None:
        return error('not_found', 'Server not found.', 404)
    raw = issue_enroll_token(server)
    control_url = public_url(request, '').rstrip('/')
    audit(ControlEvent.Action.AGENT_ENROLL_TOKEN, actor=request.user, server_id=server.pk)
    return data_response({
        'command': install_command(control_url, raw),
        'token_expires_at': server.enroll_expires_at.isoformat().replace('+00:00', 'Z'),
        'steps': [
            'Log in to the server as root (or a user with sudo).',
            'Paste the command and press Enter.',
            'Wait until the server shows Online here (under a minute).',
        ],
    })


def _jobs_qs():
    return AgentJob.objects.select_related('server', 'stack', 'created_by')


@vendor_auth(methods={'GET'})
def jobs(request):
    qs = _jobs_qs()
    for field, lookup in (('server', 'server_id'), ('stack', 'stack_id')):
        value, err = _query_id(request, field)
        if err:
            return err
        if value is not None:
            qs = qs.filter(**{lookup: value})
    tenant_id, err = _query_id(request, 'tenant')
    if err:
        return err
    if tenant_id is not None:
        qs = qs.filter(stack__tenant_id=tenant_id)
    status = request.GET.get('status', '').lower()
    if status in AgentJob.Status.values:
        qs = qs.filter(status=status)
    return paginate(request, qs.order_by('-created_at'), job_data)


@vendor_auth(methods={'GET'})
def job_detail(request, job_id):
    job = _jobs_qs().filter(pk=job_id).first()
    if job is None:
        return error('not_found', 'Job not found.', 404)
    after, err = _integer(request.GET.get('after', 0), 'after', minimum=0)
    if err:
        return err
    lines = list(job.logs.filter(seq__gt=after).order_by('seq')[:500])
    return data_response({
        'job': job_data(job),
        'lines': [{'seq': line.seq, 'ts': line.ts.isoformat().replace('+00:00', 'Z'),
                   'stream': line.stream, 'text': line.text} for line in lines],
        'next_after': lines[-1].seq if lines else after,
    })


@vendor_auth(permission='servers.manage', methods={'POST'})
@idempotent
def job_cancel(request, job_id):
    with transaction.atomic():
        job = AgentJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None:
            return error('not_found', 'Job not found.', 404)
        if not job.is_open:
            return error('job_finished', 'This job has already finished.', 409)
        if job.status == AgentJob.Status.QUEUED:
            job.status = AgentJob.Status.CANCELLED
            job.finished_at = timezone.now()
            job.secrets_sealed = ''
            job.error = 'Cancelled before it started.'
            if job.stack_id and job.kind == AgentJob.Kind.PROVISION_STACK:
                CloudStack.objects.filter(pk=job.stack_id).update(status=CloudStack.Status.FAILED)
        else:
            job.cancel_requested = True
        job.save()
        audit(ControlEvent.Action.JOB_CANCEL, actor=request.user,
              tenant=job.stack.tenant if job.stack_id else None, job_id=job.pk, kind=job.kind)
    return data_response(job_data(_jobs_qs().get(pk=job.pk)))


def _stacks_qs():
    return CloudStack.objects.select_related('tenant', 'server')


@vendor_auth(methods={'GET', 'POST'})
def stacks(request):
    if request.method == 'POST':
        denied = _permission(request, 'servers_manage')
        return denied or _create_stack(request)
    qs = _stacks_qs()
    for field, lookup in (('tenant', 'tenant_id'), ('server', 'server_id')):
        value, err = _query_id(request, field)
        if err:
            return err
        if value is not None:
            qs = qs.filter(**{lookup: value})
    now = timezone.now()
    return paginate(request, qs.order_by('slug'), lambda s: stack_data(s, now=now))


STACK_FIELDS = {'tenant_id', 'server_id', 'slug', 'api_domain', 'panel_domain', 'server_image',
                'image_source', 'image_url', 'image_sha256', 'panel_image', 'time_zone',
                'admin_email', 'org_name', 'branch_id', 'panel_locale', 'panel_currency',
                'panel_loyalty', 'adopt', 'stack_dir', 'compose_project', 'branch_token',
                'admin_password'}


@idempotent
def _create_stack(request):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, STACK_FIELDS)
    if err:
        return err
    tenant_id, err = _integer(body.get('tenant_id'), 'tenant_id')
    if err:
        return err
    server_id, err = _integer(body.get('server_id'), 'server_id')
    if err:
        return err
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    server = Server.objects.filter(pk=server_id).first()
    if tenant is None:
        return _field_error('tenant_id', 'Restaurant not found.')
    if server is None:
        return _field_error('server_id', 'Server not found.')
    adopt = body.get('adopt', False)
    if not isinstance(adopt, bool):
        return _field_error('adopt', 'Enter true or false.')
    text = {key: str(body.get(key) or '').strip()
            for key in STACK_FIELDS - {'tenant_id', 'server_id', 'adopt'}}
    slug = text['slug'] or (tenant.slug or '').split('-')[0]
    try:
        with transaction.atomic():
            stack, job = new_stack(
                tenant=tenant, server=server, slug=slug, server_image=text['server_image'],
                admin_email=text['admin_email'], user=request.user,
                api_domain=text['api_domain'], panel_domain=text['panel_domain'],
                panel_image=text['panel_image'], time_zone=text['time_zone'],
                org_name=text['org_name'], branch_id=text['branch_id'],
                image_source=text['image_source'] or 'local', image_url=text['image_url'],
                image_sha256=text['image_sha256'], panel_locale=text['panel_locale'],
                panel_currency=text['panel_currency'], panel_loyalty=text['panel_loyalty'],
                adopt=adopt, stack_dir=text['stack_dir'], compose_project=text['compose_project'],
                branch_token=text['branch_token'], admin_password=text['admin_password'],
            )
            audit(ControlEvent.Action.STACK_CREATE, actor=request.user, tenant=tenant,
                  stack_id=stack.pk, slug=stack.slug, server_id=server.pk, adopted=adopt)
            if job is not None:
                audit(ControlEvent.Action.JOB_QUEUE, actor=request.user, tenant=tenant,
                      job_id=job.pk, kind=job.kind, server_id=server.pk)
    except ServerInputError as exc:
        return _validation(exc.errors)
    return data_response({'stack': stack_data(stack), 'job': job_data(job) if job else None},
                         status=201)


@vendor_auth(methods={'GET', 'PATCH'})
def stack_detail(request, stack_id):
    stack = _stacks_qs().filter(pk=stack_id).first()
    if stack is None:
        return error('not_found', 'Cloud stack not found.', 404)
    if request.method == 'GET':
        data = stack_data(stack)
        data['jobs'] = [job_data(j) for j in stack.jobs.select_related('server', 'created_by')
                        .order_by('-created_at')[:20]]
        return data_response(data)
    denied = _permission(request, 'servers_manage')
    return denied or _update_stack(request, stack)


@idempotent
def _update_stack(request, stack):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'backup_every_hours', 'notes', 'panel_image', 'status'})
    if err:
        return err
    if 'backup_every_hours' in body:
        hours, err = _integer(body['backup_every_hours'], 'backup_every_hours', minimum=0,
                              maximum=24 * 30)
        if err:
            return err
        stack.backup_every_hours = hours
    if 'notes' in body:
        stack.notes = str(body['notes'] or '')[:5000]
    if 'panel_image' in body:
        value = str(body['panel_image'] or '')
        if value and not IMAGE_RE.match(value):
            return _field_error('panel_image', 'Enter a Docker image.')
        stack.panel_image = value
    if 'status' in body:
        # Only to mark a stack retired, or to adopt one set up by hand.
        if body['status'] not in (CloudStack.Status.READY, CloudStack.Status.STOPPED):
            return _field_error('status', 'Use ready or stopped.')
        stack.status = body['status']
    stack.save()
    audit(ControlEvent.Action.STACK_UPDATE, actor=request.user, tenant=stack.tenant,
          stack_id=stack.pk, fields=sorted(body))
    return data_response(stack_data(stack))


@vendor_auth(permission='servers.manage', methods={'POST'})
@idempotent
def stack_jobs(request, stack_id):
    stack = _stacks_qs().filter(pk=stack_id).first()
    if stack is None:
        return error('not_found', 'Cloud stack not found.', 404)
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'kind', 'params'})
    if err:
        return err
    kind = body.get('kind')
    if kind not in STACK_JOBS:
        return _field_error('kind', 'Use upgrade_stack, backup_stack, health or restart_stack.')
    params = body.get('params') or {}
    if not isinstance(params, dict):
        return _field_error('params', 'params must be an object.')
    extra = {}
    if kind == AgentJob.Kind.UPGRADE_STACK:
        image = str(params.get('server_image') or '')
        if not IMAGE_RE.match(image):
            return _field_error('params', 'Give the new server image (alpha_pos_server:<tag>).')
        source = params.get('image_source') or 'local'
        if source not in ('local', 'pull'):
            return _field_error('params', 'image_source must be local or pull.')
        extra = {'server_image': image, 'image_source': source}
    elif kind == AgentJob.Kind.BACKUP_STACK and params.get('retain') is not None:
        retain, err = _integer(params['retain'], 'params', minimum=1, maximum=365)
        if err:
            return err
        extra = {'retain': retain}
    if AgentJob.objects.filter(stack=stack, status__in=('queued', 'running')).exists():
        return error('job_running', 'A job is already queued or running for this stack.', 409)
    if stack.status in (CloudStack.Status.DRAFT, CloudStack.Status.PROVISIONING):
        return error('stack_not_ready', 'The stack is still being set up.', 409)
    job = queue_job(server=stack.server, stack=stack, kind=kind,
                    params=stack_params(stack, **extra), user=request.user)
    audit(ControlEvent.Action.JOB_QUEUE, actor=request.user, tenant=stack.tenant, job_id=job.pk,
          kind=kind, server_id=stack.server_id, params=extra)
    return data_response(job_data(_jobs_qs().get(pk=job.pk)), status=201)


@vendor_auth(permission='secrets.reveal', methods={'POST'})
@idempotent
def stack_reveal(request, stack_id):
    stack = _stacks_qs().filter(pk=stack_id).first()
    if stack is None:
        return error('not_found', 'Cloud stack not found.', 404)
    audit(ControlEvent.Action.STACK_REVEAL, actor=request.user, tenant=stack.tenant,
          stack_id=stack.pk)
    return data_response(reveal(stack))
