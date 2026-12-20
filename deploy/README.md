# Invite-only pilot on AWS

The Mumbai pilot runs the built React app, job API, FFmpeg and CPU Whisper on one EC2 instance. Bedrock receives transcript text and sampled JPEG frames for recipe extraction. The pilot keeps video, audio-derived artifacts and SQLite on the encrypted instance disk. The regular Whisper run uses two Bedrock requests and requires no S3 bucket.

## AWS and hostname

Review `pilot.yaml` in `ap-south-1` with the intended AWS profile, a public subnet with an Internet Gateway route, an Ubuntu 24.04 amd64 AMI and a unique Cognito domain prefix. Choose an eligible instance type, check current compute, disk and IPv4 credit usage, and use a new stack so pilot teardown can remove its disk and user pool together. Create and review the change set before executing it. The stack exposes TCP 80/443 for the website and certificate validation. Use Session Manager for instance administration.

Leave `Hostname` empty to use the stack's assigned public IPv4 address and a short-lived IP certificate. If you supply a DNS hostname, point it at the stack's public IP before requesting the certificate. The instance schedules shutdown at boot, with termination and disk deletion at the end of its 120-minute maximum window. The worker accepts up to eight uploads for that deployment, with two Bedrock calls per regular job. [IP certificates in Certbot](https://letsencrypt.org/2026/03/11/shorter-certs-certbot)

## Install the worker and static app

Place the reviewed revision at `/opt/andaaz-se`. Install FFmpeg with FFprobe, Python 3.12, uv, Node and npm, and the pinned `whisper-cli` release available to the system service. Place the multilingual `ggml-base.bin` at `/opt/andaaz-se-models/ggml-base.bin`. The initial local check uses Whisper.cpp v1.9.4. Use `uv sync --locked --python /usr/bin/python3.12` in the checkout, then `npm --prefix frontend ci` and `npm --prefix frontend run build`.

For automated setup on a fresh Ubuntu instance, copy the reviewed revision to `/opt/andaaz-se` and run `bash /opt/andaaz-se/deploy/bootstrap-pilot.sh PUBLIC_URL ISSUER USER_POOL_ID APP_CLIENT_ID` as root through Session Manager. Use the corresponding stack outputs. This builds the frontend, installs the pinned services and configures the trusted proxy. Keep the worker and authentication proxy on loopback.

Create the unprivileged `andaaz` service account. Install `andaaz-worker.service` under `/etc/systemd/system/`. In a root-only `/etc/andaaz-se/worker.env` set `ANDAAZ_PUBLIC_ORIGIN=https://YOUR_HOSTNAME` and `ANDAAZ_PROXY_TOKEN` to a locally generated, random URL-safe secret of at least 32 characters. The worker uses the EC2 role for Bedrock. Keep AWS CLI credentials on the operator's machine.

## Connect Cognito and HTTPS

Configure OAuth2 Proxy with the following settings. Read the client secret from Cognito into its protected service configuration. Keep the client and cookie secrets out of the repo, stack outputs and logs.

| Setting | Value |
| --- | --- |
| Identity provider | `oidc`, using the stack's `Issuer` and `AppClientId` |
| Browser callback | `https://YOUR_HOSTNAME/oauth2/callback` |
| Scopes and user identity | `openid email profile`. Use the OIDC subject that OAuth2 Proxy returns as `X-Auth-Request-User`. |
| Listener and upstream | `127.0.0.1:4180`, with a static upstream since Nginx serves the app |
| Proxy settings | Enable reverse proxy and `set-xauthrequest`. Trust only `127.0.0.1/32`. Use an `S256` code challenge. Require an HttpOnly, secure SameSite=Lax cookie with a one-hour expiry, and keep query strings containing OAuth codes out of request logs. |
| Sign-in policy | Use the invite-only pool. Allow verified email addresses from that pool. |

Copy `nginx-pilot.conf.example`, replace `HOSTNAME` and set the certificate paths. Write a root-only `/etc/nginx/andaaz-proxy-token.conf` containing `proxy_set_header X-Andaaz-Proxy-Token "YOUR_SECRET";` using the same secret as the worker. The proxy replaces the job owner header with the authenticated subject on every API request. Run `nginx -t` before starting the site and use the OAuth2 Proxy [Nginx integration reference](https://oauth2-proxy.github.io/oauth2-proxy/7.13.x/configuration/integrations/nginx/) when setting up the auth subrequest.

## Pilot acceptance and cleanup

Use two separate administrator-created Cognito accounts for verification. Check that the public URL prompts for sign-in. Upload a short, approved Hindi MP4, poll to a completed recipe, seek video playback and load a cue image. Open its job URL with the second account and confirm that the status, recipe, video and cue are inaccessible. Confirm that a retry by the owner returns the original job, test a clip near the upload limit, and restart the instance worker to check playback of the saved job.

Set the pilot end date and retention window before inviting testers. Use a fresh pilot disk and schedule teardown at that date. Verify instance and disk deletion after deleting the stack. Review any additional backups, DNS records and separately provisioned certificates for cleanup. Keep development recordings and human labels in private storage with their own agreed retention dates.
