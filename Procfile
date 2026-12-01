# Render web/API process only. Background execution is deployed separately via
# deploy/external-worker/compose.yaml and must not compete with the web instance.
web: DJANGO_ENV=production bash deploy/web/start.sh
