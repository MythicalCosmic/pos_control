from django.urls import path

from servers import agent_views


urlpatterns = [
    path('install.sh', agent_views.install_sh, name='agent-install'),
    path('agent.py', agent_views.agent_py, name='agent-script'),
    path('enroll', agent_views.agent_enroll, name='agent-enroll'),
    path('poll', agent_views.agent_poll, name='agent-poll'),
    path('jobs/<int:job_id>/log', agent_views.agent_job_log, name='agent-job-log'),
    path('jobs/<int:job_id>/finish', agent_views.agent_job_finish, name='agent-job-finish'),
]
