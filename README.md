# AK Agent Server

Your VPS becomes the **hands** for the AK Agent phone app.

- The **phone app** is the face: chat, images, files.
- Any **OpenAI-compatible API** is the brain: OpenAI, OpenRouter, Groq, a local
  server, whatever you have a key for.
- **This server** is the hands: it writes files, runs commands, builds websites
  and apps, and serves the result on a URL you can open on your phone.

You do not change the app. You point its base URL at this server, paste the
token, and it works.

```
phone app  --->  AK Agent Server (your VPS)  --->  model provider (API key)
                        |
                        +-- files, shell, zip, published websites
```

## Install on Ubuntu in one command

On the VPS, as root:

```bash
curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash
```

It installs Python, the server and a systemd service, and asks two questions:

1. **Model provider base URL**: everything before `/chat/completions`.
   For OpenAI that is `https://api.openai.com/v1`.
2. **Model provider API key**.

At the end it prints exactly what to type into the app:

```
Base URL : http://YOUR_SERVER_IP:8080/v1
API key  : <a long random token it generated for you>
Model    : press "Fetch model list" and pick one
```

In the app: **Settings**, paste those three, **Save**. Chat and Code both work
from then on.

If `ufw` is active, open the port once:

```bash
sudo ufw allow 8080/tcp
```

## Docker option

```bash
git clone https://github.com/AKgame47/AK-Agent-Server.git
cd AK-Agent-Server
cp agent.env.example agent.env     # then edit it: provider URL, key, token
docker compose up -d
```

Built files land in `./workspace` on the host.

## What the model can do through this server

| Tool | What it does |
| --- | --- |
| `write_file` | Create or overwrite any text file in the workspace (websites, apps, scripts) |
| `read_file` | Read a file back |
| `list_files` | List what exists, so it can work on a project over several turns |
| `delete_file` | Remove a file or an empty folder |
| `create_zip` | Zip files or folders, ready to download |
| `run_shell` | Run a real command on the VPS: `npm create`, `pip install`, builds, tests |
| `publish_site` | Serve a folder over HTTP and return its public URL |

So "make me a landing page and put it online" ends with a link you can open on
the phone, not a description of code.

### Code mode keeps working

The AK Agent app runs its own file tools on the phone in Code mode. When the
app sends its own `tools` list, this server does **not** add its own: it passes
the request straight through to the model and streams the reply back. The
phone's tools keep doing the work. When the app sends no tools (Chat mode), the
server runs its own tool loop.

## Settings

Everything lives in `/etc/ak-agent/agent.env` (mode 600). Edit with
`sudo nano /etc/ak-agent/agent.env`, then `sudo systemctl restart ak-agent`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `AK_UPSTREAM_BASE_URL` | required | Model provider base URL |
| `AK_UPSTREAM_API_KEY` | required | Model provider key (stays on the server) |
| `AK_AGENT_TOKEN` | required | The token the app sends. The server refuses to start without one |
| `AK_AGENT_MODEL` | empty | Default model when the app sends none |
| `AK_AGENT_PORT` | 8080 | Port to listen on |
| `AK_AGENT_HOST` | 0.0.0.0 | Bind address |
| `AK_AGENT_WORKDIR` | /opt/ak-agent/workspace | Where built files live |
| `AK_AGENT_ALLOW_SHELL` | true | Set false to remove `run_shell` |
| `AK_AGENT_SHELL_TIMEOUT` | 120 | Seconds before a command is killed |
| `AK_AGENT_MAX_STEPS` | 12 | Tool steps per request before it stops |
| `AK_AGENT_PUBLIC_URL` | empty | Set to `https://agent.example.com` when a proxy is in front, so preview links are right |

## Security, honestly

- **The token is the lock.** Anyone with it can use your model key and run
  shell commands on the VPS. The server will not start without one.
- **`run_shell` is real.** It runs as the unprivileged `akagent` user, inside
  the workspace folder, with a timeout, but it is still a real shell on a real
  machine. Set `AK_AGENT_ALLOW_SHELL=false` if you would rather it only write
  files.
- **Preview sites are public** to anyone who has the URL. The name in the URL
  is what protects them.
- **Plain HTTP** means the token travels unencrypted. On a VPS that matters.
  The cheap fix is Caddy in front of it:

  ```bash
  sudo apt install -y caddy
  sudo caddy reverse-proxy --from agent.yourdomain.com --to 127.0.0.1:8080
  ```

  Then set `AK_AGENT_HOST=127.0.0.1`, `AK_AGENT_PUBLIC_URL=https://agent.yourdomain.com`,
  and use `https://agent.yourdomain.com/v1` as the app's base URL.
- The API key never goes to the phone. Only the token does.

## Endpoints

- `GET /healthz`: no auth, says the server is up
- `GET /v1/models`: the provider's model list, plus the configured default
- `POST /v1/chat/completions`: chat, streaming or not
- `GET /preview/<name>/`: a published site
- `GET /`: a small chat page for the browser, so you can test without the app

## Troubleshooting

```bash
systemctl status ak-agent          # is it running
journalctl -u ak-agent -n 50       # why it is not
curl http://127.0.0.1:8080/healthz # does it answer locally
```

- **App says "cannot connect"**: wrong IP, wrong port, or the firewall. Try the
  `curl` above on the VPS, then the same URL from the phone browser.
- **"invalid or missing token"**: the token in the app does not match
  `AK_AGENT_TOKEN` in the settings file.
- **Model errors**: the provider URL or key. The app shows the provider's own
  message.
- **Long jobs stop after a while**: raise `AK_AGENT_MAX_STEPS`.

## Update

```bash
curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash
```

The installer keeps your existing settings file and token.

## Remove

```bash
sudo systemctl disable --now ak-agent
sudo rm -f /etc/systemd/system/ak-agent.service
sudo systemctl daemon-reload
sudo rm -rf /opt/ak-agent /etc/ak-agent
```

## What was tested

`test_e2e.py` runs the server against a fake OpenAI-compatible provider and
checks 21 things: auth rejection, the model list, the full tool loop
(write a file, publish it, fetch the published URL), streaming, pass-through of
the app's own tools, `run_shell`, the path-escape guard, and the error shape the
app expects.

```bash
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
./.venv/bin/python test_e2e.py
```

Not tested: a real paid model provider, and a clean Ubuntu image with systemd
(the installer's Python, file, venv and settings steps were run and checked;
the `apt-get` and `systemctl` steps were not). If the first run on your VPS
fails, `journalctl -u ak-agent -n 50` will say why.

## Files

| File | What |
| --- | --- |
| `ak_agent_server.py` | The whole server, one file |
| `install.sh` | Ubuntu one-command installer |
| `ak-agent.service` | systemd unit (install.sh writes this for you) |
| `Dockerfile`, `docker-compose.yml` | Docker option |
| `agent.env.example` | Settings template for Docker |
| `test_e2e.py`, `mock_upstream.py` | The test run described above |
