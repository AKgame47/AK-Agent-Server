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

**The token is a password to a shell on your VPS.** So the server listens on
127.0.0.1 only, and you reach it through HTTPS or a private network. Step 2 is
not optional.

## Step 1: install

On the VPS, as root:

```bash
curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash
```

It installs Python, the server and a systemd service, and asks two questions:

1. **Model provider base URL**: everything before `/chat/completions`.
   For OpenAI that is `https://api.openai.com/v1`.
2. **Model provider API key**.

When it finishes, the server is running but only on `127.0.0.1`. Nothing on the
internet can reach it yet. That is deliberate.

## Docker option

The container binds to `0.0.0.0` internally by design so Docker can reach the server. The host port is still published on `127.0.0.1` only, so it is reachable only from the host loopback.

## Step 2: reach it safely (do this before the app)

Pick one. Both give you an HTTPS address that only you can open.

### Option A: Tailscale, no domain, free

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8080
```

`tailscale up` prints a login link. Install Tailscale on the phone too, same
account. Then `tailscale serve status` shows your address, something like
`https://ak-vps.tail1234.ts.net`. That is your base URL plus `/v1`.

The VPS now answers on that private address only, with a real certificate, and
no port is open to the internet.

### Option B: Caddy, if you have a domain

Point an A record at the VPS first, then:

```bash
sudo apt install -y caddy
sudo caddy reverse-proxy --from agent.example.com --to 127.0.0.1:8080
```

Caddy fetches the certificate by itself. Your base URL is
`https://agent.example.com/v1`.

### Then tell the server its own address

So the links it hands back for published sites are right:

```bash
sudo nano /etc/ak-agent/agent.env      # set AK_AGENT_PUBLIC_URL=https://your.address
sudo systemctl restart ak-agent
```

## Step 3: connect the app

In the AK Agent app, **Settings**:

| Field | Value |
| --- | --- |
| Base URL | `https://your.address/v1` (from step 2) |
| API key | the token the installer printed, also in `/etc/ak-agent/agent.env` |
| Model | press **Fetch model list**, pick one |

Save. Chat and Code both work from then on.

Check it from the VPS at any time with:

```bash
curl http://127.0.0.1:8080/healthz
```

## Rotate the token

If the token was ever on a screen, in a chat, or you just want a new one:

```bash
curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash -s -- --rotate-token
```

or, from a clone, `sudo bash install.sh --rotate-token`. It backs up the old
settings file, writes a new token, restarts the service and prints the new
token. Paste it into the app; the old one stops working immediately.

## Only if you accept the risk: opening the port directly

The default is loopback for a reason. This path puts a shell password on the
open internet, in plain HTTP, where any proxy, hotspot or network in between can
read the token and replay it.

If you still want it, for a quick test on a network you trust:

```bash
sudo sed -i 's/^AK_AGENT_HOST=.*/AK_AGENT_HOST=0.0.0.0/' /etc/ak-agent/agent.env
sudo systemctl restart ak-agent
sudo ufw allow 8080/tcp
```

Then the base URL is `http://YOUR_SERVER_IP:8080/v1`. To go back to the safe
default, set `AK_AGENT_HOST=127.0.0.1` again and close the port with
`sudo ufw delete allow 8080/tcp`.

At minimum: use a long token, rotate it when you are done, and set
`AK_AGENT_ALLOW_SHELL=false` if you only need files.

## What the model can do through this server

| Tool | What it does |
| --- | --- |
| `write_file` | Create or overwrite any text file in the workspace (websites, apps, scripts) |
| `read_file` | Read a file back |
| `list_files` | List what exists, so it can work on a project over several turns |
| `delete_file` | Remove a file or an empty folder |
| `create_zip` | Zip files or folders, ready to download |
| `run_shell` | Run a real command on the VPS: `npm create`, `pip install`, builds, tests |
| `publish_site` | Serve a folder over HTTP and return its URL |

So "make me a landing page and put it online" ends with a link you can open on
the phone, not a description of code.

### Code mode keeps working

The AK Agent app runs its own file tools on the phone in Code mode. When the
app sends its own `tools` list, this server does **not** add its own: it passes
the request straight through to the model and streams the reply back. The
phone's tools keep doing the work. When the app sends no tools (Chat mode), the
server runs its own tool loop, so the VPS does the building.

## Settings

Everything lives in `/etc/ak-agent/agent.env` (mode 600). Edit with
`sudo nano /etc/ak-agent/agent.env`, then `sudo systemctl restart ak-agent`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `AK_UPSTREAM_BASE_URL` | required | Model provider base URL |
| `AK_UPSTREAM_API_KEY` | required | Model provider key (stays on the server) |
| `AK_AGENT_TOKEN` | required | The token the app sends. The server refuses to start without one |
| `AK_AGENT_MODEL` | empty | Default model when the app sends none |
| `AK_AGENT_HOST` | `127.0.0.1` | Bind address. `0.0.0.0` exposes it: see the risk section |
| `AK_AGENT_PORT` | 8080 | Port to listen on |
| `AK_AGENT_PUBLIC_URL` | empty | The HTTPS address in front of it, so preview links are right |
| `AK_AGENT_WORKDIR` | /opt/ak-agent/workspace | Where built files live |
| `AK_AGENT_ALLOW_SHELL` | true | Set false to remove `run_shell` |
| `AK_AGENT_SHELL_TIMEOUT` | 120 | Seconds before a command is killed |
| `AK_AGENT_MAX_STEPS` | 12 | Tool steps per request before it stops |

## Security

- **The token is the lock, and it opens a shell.** The server refuses to start
  without one, but a leaked token is a leaked shell.
- **Loopback by default.** Step 2 is what makes it reachable from the phone,
  through HTTPS or a private network.
- **`run_shell` is real.** It runs as the unprivileged `akagent` user, inside
  the workspace folder, with a timeout, under systemd hardening
  (`NoNewPrivileges`, `ProtectSystem=full`, writes only to its workspace). It is
  still a real shell. `AK_AGENT_ALLOW_SHELL=false` removes it.
- **Preview sites are public** to anyone who has the URL. The name in the URL
  is what protects them.
- **The provider key never reaches the phone.** Only the token does.
- **Rotate the token** when in doubt: one command, see above.

## Endpoints

- `GET /healthz`: no auth, says the server is up
- `GET /v1/models`: the provider's model list, plus the configured default
- `POST /v1/chat/completions`: chat, streaming or not
- `GET /preview/<name>/`: a published site
- `GET /`: a small chat page for the browser, so you can test on the VPS itself

## Troubleshooting

```bash
systemctl status ak-agent          # is it running
journalctl -u ak-agent -n 50       # why it is not
curl http://127.0.0.1:8080/healthz # does it answer locally
```

- **App cannot connect**: you are probably using the VPS IP instead of the
  HTTPS address from step 2. The service listens on 127.0.0.1, so a direct
  connection is refused on purpose.
- **"invalid or missing token"**: the token in the app does not match
  `AK_AGENT_TOKEN`. Rotate it and paste the new one.
- **Model errors**: the provider URL or key. The app shows the provider's own
  message.
- **Long jobs stop**: raise `AK_AGENT_MAX_STEPS`.
- **Links to published sites point at 127.0.0.1**: set `AK_AGENT_PUBLIC_URL`.

## Update

```bash
curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash
```

The installer keeps your existing settings file, token and bind address.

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
| `install.sh` | Installer, updater and token rotation |
| `ak-agent.service` | systemd unit (install.sh writes this for you) |
| `Dockerfile`, `docker-compose.yml` | Docker option |
| `agent.env.example` | Settings template for Docker |
| `test_e2e.py`, `mock_upstream.py` | The test run described above |
